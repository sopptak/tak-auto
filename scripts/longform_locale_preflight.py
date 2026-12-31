"""Credential-free speech + subtitle MP4 smoke test. Synthetic prose only.

This does not read private drafts, call private endpoints, store MP4s externally,
or publish videos. A nonzero exit leaves the production language gate closed.
"""
import asyncio
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import wave

from PIL import Image, ImageDraw
import render_longform_international as renderer
import render_longform_review as common
import longform_international_layout as layout

SAMPLES = {
    "ar": ("ar-SA-HamedNeural", [
        "في كل صباح يمكننا أن نختار عادة صغيرة تجعل يومنا أكثر هدوءا. خذ وقتا للتفكير، ثم ابدأ بما تستطيع فعله.",
        "حين نتقدم في العمر نفهم أن الوقت أثمن من كثير من الأشياء. ليس علينا أن نوافق على كل طلب أو أن نقضي يومنا في انتظار رأي الآخرين. "
        "يمكننا أن نحدد موعدا للراحة، وأن نخصص وقتا للقراءة أو للمشي أو للحديث مع شخص نحبه. "
        "إذا اتصل بنا صديق في وقت غير مناسب، نستطيع أن نجيبه بلطف ونقترح موعدا آخر. "
        "هذه ليست دعوة إلى العزلة، بل إلى احترام احتياجاتنا واحتياجات من حولنا. "
        "وفي نهاية اليوم نتذكر عملا صغيرا أنجزناه، ونفكر فيما يمكن تحسينه غدا. "
        "التغيير الهادئ يبدأ بخطوة بسيطة، ومع مرور الأيام تصبح هذه الخطوة عادة تساعدنا على أن نعيش بقدر أكبر من الطمأنينة."
    ]),
    "th": ("th-TH-NiwatNeural", [
        "ทุกเช้าเราสามารถเลือกนิสัยเล็ก ๆ ที่ทำให้วันของเราสงบขึ้น ลองหยุดคิดสักครู่ แล้วลงมือทำสิ่งที่เราทำได้",
        "เมื่อเราอายุมากขึ้น เวลาเป็นสิ่งที่มีคุณค่ามากขึ้น เราไม่จำเป็นต้องตอบตกลงทุกคำขอ หรือใช้เวลาทั้งวันเพื่อรอฟังความคิดเห็นของคนอื่น "
        "เราสามารถกำหนดเวลาพักผ่อน อ่านหนังสือ เดินเล่น หรือพูดคุยกับคนที่เรารัก หากเพื่อนโทรมาในเวลาที่ไม่สะดวก "
        "เราสามารถตอบอย่างสุภาพและนัดหมายเวลาใหม่ได้ นี่ไม่ได้หมายความว่าเราต้องแยกตัวจากสังคม "
        "แต่หมายถึงการเคารพความต้องการของทั้งตัวเราและคนรอบข้าง เมื่อสิ้นสุดวัน ลองนึกถึงสิ่งเล็ก ๆ ที่เราทำสำเร็จ "
        "แล้วคิดว่าพรุ่งนี้เราจะปรับปรุงอะไรได้บ้าง การเปลี่ยนแปลงที่ยั่งยืนเริ่มต้นจากก้าวเล็ก ๆ ที่ทำได้จริงในทุกวัน"
    ]),
}
def compact(value):
    return re.sub(r"\s+", "", value)

def layout_check(language):
    layout.LANGUAGE = language
    _, samples = SAMPLES[language]
    f = layout.font(layout.BODY_SIZE)
    for sample in samples:
        units = layout.sentence_units(sample, f)
        assert compact("".join(u[2] for u in units)) == compact(sample)
        for unit in units:
            lines, pieces = layout.wrap([unit], f)
            assert 1 <= lines <= layout.LINES
            assert compact("".join(p[-1] for p in pieces)) == compact(unit[2])
    print(f"{language}: layout coverage and shaped font pass", flush=True)

async def run(language, root):
    layout_check(language)
    common.VOICE, samples = SAMPLES[language]
    parts, cues, total = [], [], 0.0
    for idx, sample in enumerate(samples):
        print(f"{language}: real speech sample {idx+1}/{len(samples)}", flush=True)
        base = root / f"speech-{idx}.mp3"
        rendered = await asyncio.wait_for(renderer.speech_parts(sample, base, "-5%"), timeout=360)
        for spoken, mp3, marks in rendered:
            wav = mp3.with_suffix(".wav")
            common.ffmpeg("-i", mp3, "-ac", "1", "-ar", common.SAMPLE_RATE, "-c:a", "pcm_s16le", wav)
            with wave.open(str(wav), "rb") as wf:
                duration = wf.getnframes() / wf.getframerate()
            assert duration > 1 and marks and mp3.stat().st_size > 1000
            rows = layout.caption_rows(spoken, marks, duration)
            assert rows and rows[-1][1] >= duration - 0.1
            assert all(0 <= a < b <= duration + 0.01 for a,b,_ in rows)
            cues.extend((a+total,b+total,text) for a,b,text in rows)
            print(f"{language}: speech {duration:.2f}s, {len(marks)} boundaries, {len(rows)} pages", flush=True)
            parts.append(wav)
            total += duration + 0.35
    narration = root / "sample.wav"
    duration = common.merge_pcm(parts, narration, 0.35)
    assert duration >= 20 and duration < 180
    ass = root / "captions.ass"
    layout.write_ass(ass, cues)
    bg = root / "backdrop.png"
    image = Image.new("RGB", (1920,1080), "#171411")
    d = ImageDraw.Draw(image)
    d.rectangle((1130,240,1825,920), fill="#27231e")
    d.text((95,45), layout.BRAND[language].format(episode=1), font=layout.font(45), fill="#fff9eb")
    image.save(bg)
    video = root / "sample.mp4"
    common.ffmpeg("-loop","1","-framerate","12","-i",bg,"-i",narration,
        "-vf",f"ass={ass}","-t",str(duration),"-c:v","libx264","-threads","2",
        "-preset","fast","-pix_fmt","yuv420p","-c:a","aac","-b:a","64k","-ac","1","-shortest",video)
    common.ffmpeg("-xerror","-i",video,"-f","null","-")
    probe=json.loads(subprocess.check_output(["ffprobe","-v","error","-show_streams","-show_format","-of","json",str(video)]))
    streams=probe["streams"]
    assert len(streams)==2 and any(s.get("width")==1920 and s.get("height")==1080 and s["codec_name"]=="h264" for s in streams)
    assert any(s["codec_name"]=="aac" and s.get("channels")==1 for s in streams)
    assert abs(float(probe["format"]["duration"])-duration)<1
    # Inspect actual rendered frame pixels for text in the intended left body panel.
    active = cues[len(cues)//2]
    frame=root/"frame.png"
    common.ffmpeg("-ss",str((active[0]+active[1])/2),"-i",video,"-frames:v","1",frame)
    img=Image.open(frame).convert("RGB")
    def bright(box):
        return sum(1 for r,g,b in img.crop(box).getdata() if r>150 and g>100)
    assert bright((70,300,1090,850))>400, "Missing visible body captions"
    assert bright((1130,300,1825,850))<100, "Body caption spills into artwork"
    scan=subprocess.run(["ffmpeg","-hide_banner","-nostdin","-i",str(video),"-map","0:a:0","-af","silencedetect=noise=-45dB:d=3","-f","null","-"],capture_output=True,text=True,check=True)
    silences=[float(v) for v in re.findall(r"silence_duration:\s*([0-9.]+)",scan.stderr)]
    assert not silences or max(silences)<=4, "Unexpected long silence"
    print(f"{language}: REAL sample MP4 pass: {duration:.1f}s, {video.stat().st_size} bytes, {len(cues)} caption pages; full decode, left-panel pixels and silence checks passed",flush=True)

if __name__ == "__main__":
    language=sys.argv[1]
    if language not in SAMPLES:
        raise SystemExit("Use ar or th")
    if "--layout-only" in sys.argv:
        layout_check(language)
    else:
        with tempfile.TemporaryDirectory(prefix="localized-smoke-") as temp:
            asyncio.run(run(language, Path(temp)))
