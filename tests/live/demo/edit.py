"""Adds captions and the voice to what demo.py recorded: edit.py OUT FONT, with ffmpeg and Pillow. Nothing is cut or sped up."""
import json, os, subprocess, sys
from PIL import Image, ImageDraw, ImageFont
out, font = sys.argv[1:3]; marks = json.load(open(out + "/marks.json")); begin, end, late = .8, marks[-1]["t"], .15  # the recorder starts a moment later
inputs, chain, last = ["-i", out + "/raw.mp4"], [], "0:v"
scenes = [m for m in marks if m["kind"] == "scene"]
for i, m in enumerate(scenes):
    f = ImageFont.truetype(font, 34); f.set_variation_by_axes([32, 600]) if "Variable" in font else None
    w, h = int(f.getlength(m["text"])) + 72, 76; big = Image.new("RGBA", (w * 3, h * 3)); ImageDraw.Draw(big).rounded_rectangle((0, 0, w * 3 - 1, h * 3 - 1), h * 3 // 2, fill=(109, 91, 208, 245)); pill = big.resize((w, h), Image.LANCZOS)
    ImageDraw.Draw(pill).text((w / 2, h / 2), m["text"], font=f, fill="white", anchor="mm"); pill.save(f"{out}/caption{i}.png")
    a = max(begin, m["t"] - .6); b = (scenes[i + 1]["t"] - 1.4) if i + 1 < len(scenes) else end
    inputs += ["-loop", "1", "-t", str(end + 1), "-i", f"{out}/caption{i}.png"]; chain += [f"[{i + 1}:v]format=rgba,fade=in:st={a}:d=0.35:alpha=1,fade=out:st={b - .35}:d=0.35:alpha=1[c{i}]", f"[{last}][c{i}]overlay=(W-w)/2:H-h-34:enable='between(t,{a},{b})'[v{i}]"]; last = f"v{i}"
said = [m for m in marks if m["kind"] == "say"]; n = len(scenes) + 1
for i, m in enumerate(said):
    inputs += ["-i", f"{out}/say/{m['name']}.full.wav"]; ms = int((m["t"] - late) * 1000); chain.append(f"[{n + i}:a]aresample=48000,adelay={ms}|{ms}[a{i}]")
chain.append("".join(f"[a{i}]" for i in range(len(said))) + f"amix={len(said)}:normalize=0,apad[a]")
ff = ["ffmpeg", "-loglevel", "error", "-y"]
subprocess.run([*ff, *inputs, "-filter_complex", ";".join(chain), "-map", f"[{last}]", "-map", "[a]", "-ss", str(begin), "-to", str(end), "-r", "30", "-c:v", "libx264", "-preset", "slow", "-crf", "20", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-ac", "2", "-movflags", "+faststart", out + "/demo.mp4"], check=True)
subprocess.run([*ff, "-i", out + "/demo.mp4", "-an", "-vf", "fps=12,scale=1100:-1:flags=lanczos", "-c:v", "libwebp_anim", "-quality", "72", "-compression_level", "5", "-loop", "0", out + "/demo.webp"], check=True)
