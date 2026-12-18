"""Single-pass video enhancer: decode -> AI upscale -> color grade -> encode.

Replaces running filter_upscaling.py and filter_grading.py one after the other:
  * the source is decoded once and encoded once, so there is no lossy
    intermediate file, and grading happens AFTER the upscale;
  * resize, grading and RGB->YUV run on the GPU, so 8K results of the 4x models
    never reach the CPU; encoding uses NVENC;
  * near-identical consecutive frames are upscaled only once;
  * output is written in segments, so an interrupted run resumes.

Examples:
  python enhance.py -i in.mp4 -o out.mp4 --style 3d --grade increase_contrast
  python enhance.py -i in.mp4 -o test.mp4 --style 3d --start 60 --duration 10
  python enhance.py -i in.mp4 -o compare.png --compare 3d,3d-fast,anime --start 60
"""
import argparse
import hashlib
import json
import math
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from fractions import Fraction
from os import path as osp

import cv2
import numpy as np
import torch
import torch.nn.functional as F
from spandrel import ModelLoader
from tqdm import tqdm

HF = 'https://huggingface.co/Phips/{0}/resolve/main/{0}.safetensors'
ESRGAN = 'https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/{}.pth'

# name -> [(url, sha256), ...]. Two entries mean "blend the weights" (--denoise).
MODELS = {
    'nomos-compact': [(HF.format('2xNomosUni_compact_multijpg'),
                       'ea51bc7aa05c801e42c85aa84007b8bb1dcd3f11d85d5979b26b29e4c8610401')],
    'general': [(ESRGAN.format('realesr-general-x4v3'),
                 '8dc7edb9ac80ccdc30c3a5dca6616509367f05fbc184ad95b731f05bece96292'),
                (ESRGAN.format('realesr-general-wdn-x4v3'),
                 '1641f8c4464b9f097c9fdda5589273713f67cf59f3d909e0bd688f0cee269dca')],
    'animevideo': [(ESRGAN.format('realesr-animevideov3'),
                    'b8a8376811077954d82ca3fcf476f1ac3da3e8a68a4f4d71363008000a18b75d')],
}
# 3d: 3D renders / game footage, crisp edges while keeping texture.
# 3d-fast: half the GPU work, closest to the source but only mildly sharper.
# anime: flat 2D line art, turns texture into clean strokes.
STYLES = {
    '3d': 'general',
    '3d-fast': 'nomos-compact',
    'anime': 'animevideo',
}
GRADES = ['none', 'color_negative', 'cross_process', 'darker', 'increase_contrast', 'lighter',
          'linear_contrast', 'medium_contrast', 'negative', 'strong_contrast', 'vintage']
WEIGHTS_DIR = osp.join(osp.dirname(osp.abspath(__file__)), 'models', 'weights')


# ---------------------------------------------------------------------------- #
#  Models
# ---------------------------------------------------------------------------- #
def fetch(url, sha256):
    os.makedirs(WEIGHTS_DIR, exist_ok=True)
    dst = osp.join(WEIGHTS_DIR, url.rsplit('/', 1)[1])
    if not osp.isfile(dst):
        print(f'Downloading {url}')
        urllib.request.urlretrieve(url, dst + '.partial')
        os.replace(dst + '.partial', dst)
    with open(dst, 'rb') as f:
        digest = hashlib.sha256(f.read()).hexdigest()
    if digest != sha256:
        raise RuntimeError(f'Checksum mismatch for {dst}; delete the file and retry.')
    return dst


def load_model(name, denoise, device):
    files = [fetch(*spec) for spec in MODELS[name]]
    loader = ModelLoader()
    if len(files) == 1:
        desc = loader.load_from_file(files[0])
    else:
        strong, weak = (loader.load_state_dict_from_file(f) for f in files)
        desc = loader.load_from_state_dict(
            {k: denoise * strong[k] + (1 - denoise) * weak[k] for k in strong})
    half = device.type == 'cuda' and desc.supports_half
    net = desc.model.eval().requires_grad_(False).to(device, memory_format=torch.channels_last)
    return (net.half() if half else net), desc.scale, half


# ---------------------------------------------------------------------------- #
#  ffmpeg helpers
# ---------------------------------------------------------------------------- #
def probe(path):
    out = subprocess.run(
        ['ffprobe', '-v', 'error', '-show_streams', '-show_format', '-of', 'json', path],
        capture_output=True, text=True, check=True, encoding='utf-8').stdout
    info = json.loads(out)
    v = next(s for s in info['streams'] if s['codec_type'] == 'video')
    if v.get('color_transfer') in ('smpte2084', 'arib-std-b67'):
        sys.exit('HDR input is not supported: tonemap it to SDR first.')
    w, h = v['width'], v['height']
    rotation = next((abs(int(d['rotation'])) for d in v.get('side_data_list', []) if 'rotation' in d), 0)
    if rotation % 180 == 90:  # ffmpeg auto-rotates while decoding
        w, h = h, w
    avg, real = (Fraction(v[k]) if not v[k].endswith('/0') else Fraction(0)
                 for k in ('avg_frame_rate', 'r_frame_rate'))
    # r_frame_rate is the clean value for constant-rate video; avg is right for VFR.
    fps = real if avg == 0 or abs(real / avg - 1) < 0.01 else avg
    # Untagged video: HD is BT.709 by convention, SD is BT.601.
    tag = v.get('color_space', 'unknown')
    matrix = 'bt709' if tag == 'bt709' or (tag in ('unknown', 'gbr') and h >= 720) else 'bt601'
    return dict(w=w, h=h, fps=fps, matrix=matrix,
                duration=float(info['format'].get('duration') or v.get('duration') or 0),
                audio=any(s['codec_type'] == 'audio' for s in info['streams']))


def decoder_cmd(path, meta, start, frames=None):
    # Start a quarter frame early so rounding never drops the wanted frame.
    ss = max(0.0, start - 0.25 / float(meta['fps']))
    cmd = ['ffmpeg', '-v', 'error', '-nostdin', '-ss', f'{ss:.6f}', '-i', path, '-map', '0:v:0',
           '-vf', f"scale=in_color_matrix={meta['matrix']}:out_range=full"
                  ':flags=bicubic+accurate_rnd+full_chroma_int+full_chroma_inp,'
                  f"fps={meta['fps']}:start_time=0:eof_action=pass"]
    if frames is not None:
        cmd += ['-frames:v', str(frames)]
    return cmd + ['-f', 'rawvideo', '-pix_fmt', 'rgb24', 'pipe:1']


def encoder_args(encoder, cq):
    if cq is None:
        cq = 28 if encoder.endswith('_nvenc') else 20  # the two scales are not comparable
    if encoder.endswith('_nvenc'):
        args = ['-c:v', encoder, '-preset', 'p5', '-tune', 'hq', '-rc', 'vbr', '-cq', str(cq), '-b:v', '0',
                '-spatial_aq', '1']
    else:
        args = ['-c:v', encoder, '-preset', 'medium', '-crf', str(cq)]
    return args + (['-tag:v', 'hvc1'] if 'hevc' in encoder or encoder == 'libx265' else [])


def pick_encoder(requested, w, h, cq):
    """Return the first encoder that really works here at this frame size."""
    for enc in ([requested] if requested != 'auto' else ['hevc_nvenc', 'libx264']):
        r = subprocess.run(
            ['ffmpeg', '-v', 'error', '-nostdin', '-f', 'lavfi', '-i', f'color=s={w}x{h}:r=30', '-frames:v', '3',
             '-pix_fmt', 'yuv420p', *encoder_args(enc, cq), '-f', 'null', '-'], capture_output=True, text=True)
        if r.returncode == 0:
            return enc
        print(f'Encoder {enc} is not usable here: {r.stderr.strip().splitlines()[:1]}')
    sys.exit('No usable encoder.')


def grade_lut(preset, device):
    """Sample ffmpeg's own `curves` preset into a 3x256 lookup table."""
    ramp = np.repeat(np.arange(256, dtype=np.uint8)[:, None], 3, axis=1).tobytes()
    out = subprocess.run(
        ['ffmpeg', '-v', 'error', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-s', '256x1', '-i', 'pipe:0',
         '-vf', f'curves=preset={preset}', '-f', 'rawvideo', '-pix_fmt', 'rgb24', 'pipe:1'],
        input=ramp, capture_output=True, check=True).stdout
    lut = np.frombuffer(out, np.uint8).reshape(256, 3).T.copy()
    return torch.from_numpy(lut).float().div(255).to(device)


# ---------------------------------------------------------------------------- #
#  GPU work
# ---------------------------------------------------------------------------- #
class Upscaler:

    def __init__(self, name, denoise, out_size, grade, device, compiled=False):
        self.device = device
        self.net, self.scale, self.half = load_model(name, denoise, device)
        if compiled:
            self.net = torch.compile(self.net)
        self.out_w, self.out_h = out_size
        self.lut = grade_lut(grade, device) if grade != 'none' else None
        self.batch_limit = None

    def _forward(self, x):
        if self.batch_limit and len(x) > self.batch_limit:
            return torch.cat([self._forward(p) for p in x.split(self.batch_limit)])
        try:
            return self.net(x)
        except torch.cuda.OutOfMemoryError:
            if len(x) == 1:
                raise
        torch.cuda.empty_cache()
        self.batch_limit = len(x) // 2
        print(f'\nOut of VRAM, reducing batch to {self.batch_limit}')
        return self._forward(x)

    @torch.inference_mode()
    def rgb(self, frames):
        """List of HWC uint8 CPU tensors -> list of graded CHW float tensors in [0, 1]."""
        x = torch.stack([f.to(self.device, non_blocking=True) for f in frames]).permute(0, 3, 1, 2)
        x = (x.half() if self.half else x.float()).div_(255).contiguous(memory_format=torch.channels_last)
        out = []
        for y in self._forward(x):
            y = y.float().clamp_(0, 1)
            if y.shape[1:] != (self.out_h, self.out_w):
                y = F.interpolate(y[None], (self.out_h, self.out_w), mode='bicubic', antialias=True,
                                  align_corners=False)[0].clamp_(0, 1)
            out.append(self._grade(y) if self.lut is not None else y)
        return out

    def _grade(self, y):
        # Interpolate between LUT entries so the float precision is kept.
        pos = y * 255
        lo = pos.floor().clamp_(max=254)
        frac, lo = pos - lo, lo.long()
        return torch.stack([torch.lerp(t[i], t[i + 1], f) for t, i, f in zip(self.lut, lo, frac)])

    @torch.inference_mode()
    def yuv(self, rgb):
        """CHW RGB -> planar yuv420p bytes, BT.709 limited range, left-sited chroma."""
        r, g, b = rgb
        luma = 0.2126 * r + 0.7152 * g + 0.0722 * b
        chroma = torch.stack([(b - luma) / 1.8556, (r - luma) / 1.5748])
        left = F.pad(chroma, (1, 0), mode='replicate')[..., 0:-1:2]
        chroma = (left + 2 * chroma[..., 0::2] + chroma[..., 1::2]) / 4
        chroma = (chroma[:, 0::2] + chroma[:, 1::2]) / 2
        return torch.cat([(luma * 219 + 16).flatten(), (chroma * 224 + 128).flatten()]).round_().to(torch.uint8)


# ---------------------------------------------------------------------------- #
#  Pipeline threads
# ---------------------------------------------------------------------------- #
class Reader(threading.Thread):
    """Decodes frames; yields a tensor, or None for "same as the previous frame"."""

    def __init__(self, cmd, w, h, dedup, depth):
        super().__init__(daemon=True)
        self.shape, self.dedup = (h, w, 3), dedup
        self.q = queue.Queue(depth)
        self.pin = torch.cuda.is_available()
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, bufsize=0)

    def _read(self):
        buf = np.empty(self.shape, np.uint8)
        view, pos = memoryview(buf).cast('B'), 0
        while pos < len(view):
            n = self.proc.stdout.readinto(view[pos:])
            if not n:
                if pos:
                    raise RuntimeError('Decoder stopped in the middle of a frame')
                return None
            pos += n
        return buf

    def _is_repeat(self, cur, ref):
        if ref is None or self.dedup <= 0:
            return False
        diff = cv2.absdiff(cur, ref)
        h, w = self.shape[:2]
        # Mean over small blocks, then the worst block: local motion still counts.
        return cv2.resize(diff, (w // 8, h // 8), interpolation=cv2.INTER_AREA).max() <= self.dedup

    def run(self):
        try:
            ref = None  # last frame that was really upscaled, so errors cannot add up
            while (buf := self._read()) is not None:
                if self._is_repeat(buf, ref):
                    self.q.put(None)
                    continue
                ref = buf
                t = torch.from_numpy(buf)
                self.q.put(t.pin_memory() if self.pin else t)
            if self.proc.wait() != 0:
                raise RuntimeError(f'Decoder failed with exit code {self.proc.returncode}')
            self.q.put(StopIteration)
        except BaseException as e:  # handed over to the main thread
            self.q.put(e)


class Writer(threading.Thread):
    """Encodes frames into fixed-length segments; a finished segment is renamed."""

    def __init__(self, seg_path, first_seg, seg_frames, cmd):
        super().__init__(daemon=True)
        self.seg_path, self.idx, self.seg_frames, self.cmd = seg_path, first_seg, seg_frames, cmd
        self.q = queue.Queue(4)
        self.error, self.proc, self.count = None, None, 0

    def _finish_segment(self):
        self.proc.stdin.close()
        if self.proc.wait() != 0:
            raise RuntimeError(f'Encoder failed with exit code {self.proc.returncode}')
        os.replace(self.seg_path(self.idx, True), self.seg_path(self.idx))
        self.proc, self.count, self.idx = None, 0, self.idx + 1

    def _write(self, gpu_frame):
        if self.proc is None:
            self.proc = subprocess.Popen(self.cmd + [self.seg_path(self.idx, True)], stdin=subprocess.PIPE)
        self.proc.stdin.write(memoryview(gpu_frame.cpu().numpy()))
        self.count += 1
        if self.count == self.seg_frames:
            self._finish_segment()

    def run(self):
        # Keep draining after a failure, otherwise the main thread blocks on put().
        while (item := self.q.get()) is not None:
            if self.error is None:
                try:
                    self._write(item)
                except BaseException as e:
                    self.error = e
        try:
            if self.error is None and self.proc is not None:
                self._finish_segment()
        except BaseException as e:
            self.error = e

    def put(self, frame):
        if self.error:
            raise self.error
        self.q.put(frame)

    def close(self):
        self.q.put(None)
        self.join()
        if self.error:
            raise self.error

    def abort(self):
        """Stop without publishing the unfinished segment."""
        self.error = self.error or RuntimeError('aborted')
        self.q.put(None)
        self.join()
        if self.proc is not None:
            self.proc.kill()
            self.proc.wait()


# ---------------------------------------------------------------------------- #
#  Commands
# ---------------------------------------------------------------------------- #
def even(x):
    return max(2, round(x / 2) * 2)


def fingerprint(path):
    """Identify a file by content, so a fresh copy in a new Colab session still resumes."""
    size = osp.getsize(path)
    digest = hashlib.sha256(str(size).encode())
    with open(path, 'rb') as f:
        for pos in (0, size // 2, max(0, size - 2**20)):
            f.seek(pos)
            digest.update(f.read(2**20))
    return digest.hexdigest()


def resolve_model(name):
    name = STYLES.get(name, name)
    if name not in MODELS:
        sys.exit(f'Unknown style/model "{name}". Styles: {", ".join(STYLES)}. Models: {", ".join(MODELS)}')
    return name


def enhance(args, device):
    meta = probe(args.input)
    fps = meta['fps']
    size = even(meta['w'] * args.scale), even(meta['h'] * args.scale)
    total = (args.duration or max(0.0, meta['duration'] - args.start))
    total_frames = math.ceil(round(total * float(fps), 3))
    limit = total_frames if args.duration else None
    encoder = pick_encoder(args.encoder, *size, args.cq)
    model = resolve_model(args.style)

    # Segments are only reusable for the same source and the same settings.
    key = [fingerprint(args.input), model, args.denoise, size, args.grade, args.start,
           args.duration, args.dedup, encoder, args.cq, args.segment_seconds]
    digest = hashlib.sha256(json.dumps(key).encode()).hexdigest()[:10]
    parts = f'{args.output}.parts-{digest}'
    if args.force:
        shutil.rmtree(parts, ignore_errors=True)
    os.makedirs(parts, exist_ok=True)

    def seg_path(i, partial=False):
        return osp.join(parts, f'{i:05d}{".partial" if partial else ""}.mp4')

    seg_frames = max(1, round(args.segment_seconds * float(fps)))
    first = 0
    while osp.isfile(seg_path(first)):
        first += 1
    skip = first * seg_frames
    print(f"{meta['w']}x{meta['h']} -> {size[0]}x{size[1]} @ {float(fps):.3f} fps | model {model} | "
          f'grade {args.grade} | {encoder} cq {args.cq or "default"}' + (f' | resuming at segment {first}' if first else ''))

    done = repeats = 0
    began = time.time()
    if skip < total_frames:
        # Compiling takes about a minute, then every frame is ~25% cheaper.
        compiled = args.compile == 'on' or (
            args.compile == 'auto' and device.type == 'cuda' and sys.platform == 'linux' and total_frames - skip > 1000)
        up = Upscaler(model, args.denoise, size, args.grade, device, compiled)
        writer = Writer(seg_path, first, seg_frames, [
            'ffmpeg', '-v', 'error', '-nostdin', '-y', '-f', 'rawvideo', '-pix_fmt', 'yuv420p',
            '-s', f'{size[0]}x{size[1]}', '-r', str(fps), '-i', 'pipe:0', *encoder_args(encoder, args.cq),
            '-vf', 'setparams=range=tv:colorspace=bt709:color_primaries=bt709:color_trc=bt709',
            '-pix_fmt', 'yuv420p', '-video_track_timescale', str(fps.numerator * 16)])
        reader = Reader(
            decoder_cmd(args.input, meta, args.start + float(skip / fps), limit - skip if limit else None),
            meta['w'], meta['h'], args.dedup, args.batch * 2 + 2)
        writer.start()
        reader.start()
        bar = tqdm(total=total_frames, initial=skip, unit='frame', smoothing=0.05, mininterval=1)
        last = None
        try:
            end = False
            while not end:
                fresh, order = [], []  # order: index into `fresh`, or -1 for the previous output
                while len(fresh) < args.batch and len(order) < args.batch * 8:
                    item = reader.q.get()
                    if item is StopIteration:
                        end = True
                        break
                    if isinstance(item, BaseException):
                        raise item
                    if item is not None:
                        fresh.append(item)
                    order.append(len(fresh) - 1)
                outs = [up.yuv(y) for y in up.rgb(fresh)] if fresh else []
                for i in order:
                    writer.put(outs[i] if i >= 0 else last)
                last = outs[-1] if outs else last
                done += len(order)
                repeats += len(order) - len(fresh)
                bar.update(len(order))
            writer.close()
        except BaseException:
            reader.proc.kill()
            writer.abort()
            raise
        finally:
            bar.close()
    took = time.time() - began

    segs = []
    while osp.isfile(seg_path(len(segs))):
        segs.append(osp.abspath(seg_path(len(segs))).replace('\\', '/').replace("'", "'\\''"))
    if not segs:
        sys.exit('No frames were decoded; check --start/--duration.')
    listing = osp.join(parts, 'segments.txt')
    with open(listing, 'w', encoding='utf-8') as f:
        f.writelines(f"file '{s}'\n" for s in segs)

    # Audio is copied once from the source, so segment joints cannot cause gaps.
    cmd = ['ffmpeg', '-v', 'error', '-nostdin', '-y', '-f', 'concat', '-safe', '0', '-i', listing]
    if meta['audio']:
        cut = (['-ss', str(args.start)] if args.start else []) + (['-t', str(args.duration)] if args.duration else [])
        cmd += [*cut, '-i', args.input, '-map', '0:v:0', '-map', '1:a:0']
    tag = ['-tag:v', 'hvc1'] if 'hevc' in encoder or encoder == 'libx265' else []
    tmp = osp.join(parts, 'final.mp4')
    subprocess.run([*cmd, '-c', 'copy', *tag, '-movflags', '+faststart', tmp], check=True)
    os.replace(tmp, args.output)
    if not args.keep_parts:
        shutil.rmtree(parts)
    if done:
        print(f'{done} frames in {took:.1f}s = {done / took:.2f} fps ({repeats} repeated frames skipped)')
        if args.duration:
            whole = meta['duration'] * float(fps) / (done / took) / 3600
            print(f'At this speed the whole video would take about {whole:.1f} h')
    print(f'Saved to {args.output}')


def compare(args, device):
    """Write a PNG with the same crop from bicubic and from every listed style."""
    meta = probe(args.input)
    raw = subprocess.run(decoder_cmd(args.input, meta, args.start, 1), stdout=subprocess.PIPE, check=True).stdout
    frame = np.frombuffer(raw, np.uint8).reshape(meta['h'], meta['w'], 3).copy()
    size = even(meta['w'] * args.scale), even(meta['h'] * args.scale)
    if args.crop:
        cx, cy, cw, ch = (round(int(v) * args.scale) for v in args.crop.split(','))
    else:
        cw, ch = size[0] // 4, size[1] // 4
        cx, cy = (size[0] - cw) // 2, (size[1] - ch) // 2
    tiles = [('bicubic', cv2.resize(frame, size, interpolation=cv2.INTER_CUBIC))]
    for style in args.compare.split(','):
        y = Upscaler(resolve_model(style), args.denoise, size, args.grade, device).rgb([torch.from_numpy(frame)])[0]
        tiles.append((style, (y * 255).round().byte().permute(1, 2, 0).cpu().numpy()))
    cells = []
    for name, img in tiles:
        img = img[cy:cy + ch, cx:cx + cw].copy()
        for color, width in ((0, 0, 0), 4), ((255, 255, 255), 2):
            cv2.putText(img, name, (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.9, color, width, cv2.LINE_AA)
        cells.append(img)
    cols = math.ceil(math.sqrt(len(cells)))
    cells += [np.zeros_like(cells[0])] * (-len(cells) % cols)
    grid = np.vstack([np.hstack(cells[i:i + cols]) for i in range(0, len(cells), cols)])
    ok, png = cv2.imencode('.png', cv2.cvtColor(grid, cv2.COLOR_RGB2BGR))
    with open(args.output, 'wb') as f:
        f.write(png.tobytes())
    print(f'Saved to {args.output}')


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('-i', '--input', required=True)
    p.add_argument('-o', '--output', required=True, help='Output .mp4 (or .png with --compare)')
    p.add_argument('--style', default='3d', help=f'Style ({", ".join(STYLES)}) or model ({", ".join(MODELS)})')
    p.add_argument('-s', '--scale', type=float, default=2)
    p.add_argument('--denoise', type=float, default=0.5, help='Model "general" only: 0 keeps noise, 1 removes it')
    p.add_argument('--grade', default='none', choices=GRADES, help='ffmpeg curves preset, applied after upscaling')
    p.add_argument('--start', type=float, default=0, help='Start time in seconds')
    p.add_argument('--duration', type=float, default=None, help='Only process this many seconds')
    p.add_argument('--batch', type=int, default=1, help='Frames per GPU batch')
    p.add_argument('--compile', default='auto', choices=['auto', 'on', 'off'],
                   help='torch.compile the model. auto: on Linux when more than 1000 frames remain')
    p.add_argument('--dedup', type=float, default=0.5,
                   help='Reuse the last result when no 8x8 block changed by more than this many levels; 0 = off')
    p.add_argument('--encoder', default='auto', help='auto | hevc_nvenc | h264_nvenc | av1_nvenc | libx264 | libx265')
    p.add_argument('--cq', type=int, default=None,
                   help='CQ/CRF, lower = better and larger. Default: 28 for NVENC, 20 for x264/x265')
    p.add_argument('--segment_seconds', type=float, default=60, help='Resume granularity')
    p.add_argument('--force', action='store_true', help='Ignore segments from an interrupted run')
    p.add_argument('--keep_parts', action='store_true', help='Keep the segment folder after success')
    p.add_argument('--compare', metavar='STYLES', help='Comma separated styles: write a comparison PNG and exit')
    p.add_argument('--crop', metavar='X,Y,W,H', help='Region for --compare, in source pixels')
    args = p.parse_args()

    if not osp.isfile(args.input):
        sys.exit(f'Input not found: {args.input}')
    if args.batch < 1 or args.scale <= 0:
        sys.exit('--batch must be >= 1 and --scale must be > 0')
    os.makedirs(osp.dirname(osp.abspath(args.output)), exist_ok=True)
    device = torch.device('cuda' if torch.cuda.is_available() else 'cpu')
    if device.type == 'cpu':
        print('WARNING: no CUDA GPU found, this will be extremely slow.')
    torch.backends.cudnn.benchmark = True
    (compare if args.compare else enhance)(args, device)


if __name__ == '__main__':
    main()
