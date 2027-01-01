"""Read coherent paragraph pages with sentence-ahead karaoke and a fixed hierarchy."""
import base64
import json
import os
from pathlib import Path
import re

CAPTION_SIZE = 82
CAPTION_WIDTH = 1030
CAPTION_LINES = 3
TITLE_SIZE = 58
CHAPTER_SIZE = 78
HEADER_WIDTH = 1700


def caption_font():
    from PIL import ImageFont
    p = "C:/Windows/Fonts/NotoSansKR-VF.ttf" if os.name=="nt" else "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"
    font=ImageFont.truetype(p,CAPTION_SIZE,index=0 if os.name=="nt" else 1)
    if os.name=="nt":
        try: font.set_variation_by_name("Bold")
        except Exception: pass
    return font


def wrap_words(units,font):
    """Keep reading-unit identity across wrapped lines."""
    line,output,lines="",[],1
    for i,unit in enumerate(units):
        for j,word in enumerate(unit[2].split()):
            trial=(line+" "+word).strip()
            if font.getlength(word) > CAPTION_WIDTH:
                raise ValueError("Caption word exceeds the readable panel")
            if line and font.getlength(trial)>CAPTION_WIDTH:
                line=word; lines+=1
                output.append((i,j==0,r"\N",word))
            else:
                separator=" " if line else ""
                line=trial
                output.append((i,j==0,separator,word))
    return lines,output


def sentence_units(source,font):
    """Complete sentences first; clauses only when one sentence cannot fit."""
    def units_from_matches(matches,offset):
        for match in matches:
            value=match.group()
            stripped=value.strip()
            if stripped:
                start=offset+match.start()+len(value)-len(value.lstrip())
                yield (start,start+len(stripped),stripped)
    pattern=r".+?(?:[.!?。！？…]+[\x22'”’」』]*(?=\s|$)|$)"
    sentences=list(units_from_matches(re.finditer(pattern,source),0))
    output=[]
    for unit in sentences:
        if wrap_words([unit],font)[0]<=CAPTION_LINES:
            output.append(unit); continue
        clauses=list(units_from_matches(re.finditer(r".+?(?:[,;:，；、](?=\s|$)|$)",unit[2]),unit[0]))
        for clause in clauses:
            if wrap_words([clause],font)[0]<=CAPTION_LINES:
                output.append(clause); continue
            # Last resort for one exceptionally long unpunctuated clause.
            current=None
            for w in re.finditer(r"\S+",clause[2]):
                start,end=clause[0]+w.start(),clause[0]+w.end()
                candidate=(current[0] if current else start,end,source[current[0] if current else start:end])
                if current and wrap_words([candidate],font)[0]>CAPTION_LINES:
                    output.append(current); current=(start,end,w.group())
                else: current=candidate
            if current: output.append(current)
    return output


def ass_safe(s):
    return s.replace("\\","").replace("{","(").replace("}",")")


def caption_rows(text,boundaries,duration):
    """Preserve the actual prose; display natural reading blocks and highlight complete sentences."""
    source=re.sub(r"\s+"," ",text).strip()
    font=caption_font()
    units=sentence_units(source,font)
    if not units: raise ValueError("No caption sentences")
    anchors=[]; cursor=0
    for event in boundaries:
        word=event["text"].strip()
        if not word: continue
        pos=source.find(word,cursor)
        when=float(event["offset"])/10_000_000
        if pos<0 or pos-cursor>36 or when>=duration: continue
        anchors.append((pos,when)); cursor=pos+len(word)
    if not anchors: raise ValueError("No speech boundaries for captions")
    def start_at(pos):
        direct=next(((p,t) for p,t in anchors if p>=pos),None)
        if direct and direct[0]==pos:
            return direct[1]
        # Rare token mismatch: interpolate nearby actual speech positions.
        left=next(((p,t) for p,t in reversed(anchors) if p<pos),(0,0.0))
        right=direct or (len(source),duration)
        return max(0.0,min(duration-.01,left[1]+(right[1]-left[1])*(pos-left[0])/max(1,right[0]-left[0])))
    pages=[]; page=[]
    for unit in units:
        if page and (wrap_words(page+[unit],font)[0]>CAPTION_LINES or
                     page[-1][2].endswith(("?”", "!”", ".”", "?"))):
            pages.append(page);page=[unit]
        else: page.append(unit)
    if page: pages.append(page)
    result=[]
    for i,page in enumerate(pages):
        start=start_at(page[0][0])
        stop=start_at(pages[i+1][0][0]) if i+1<len(pages) else duration
        if stop<=start: raise ValueError("Paragraph timing does not advance")
        _,wrapped=wrap_words(page,font)
        begins=[start_at(unit[0]) for unit in page]
        pieces=[]
        for unit_id,first,sep,word in wrapped:
            tag=""
            if first:
                a=begins[unit_id]
                b=begins[unit_id+1] if unit_id+1<len(begins) else stop
                # One karaoke tag per sentence/meaning unit, not per letter/word.
                tag="{\\k%d}" % max(1,round((b-start)*100)-round((a-start)*100))
            pieces.append(sep+tag+ass_safe(word))
        result.append((start,stop,"".join(pieces)))
    return result


def ass_time(seconds):
    cs=max(0,round(seconds*100))
    return f"{cs//360000}:{cs//6000%60:02}:{cs//100%60:02}.{cs%100:02}"


def display_title(item):
    for line in item["script"].splitlines():
        if line.startswith("# "): return line[2:].strip()
    return item["title"]


def display_chapter(title):
    if title.startswith("다섯 가지 요약:"): return "다섯 가지 핵심 정리"
    return title


def header_size(value, maximum, minimum=40):
    from PIL import ImageFont
    p="C:/Windows/Fonts/NotoSansKR-VF.ttf" if os.name=="nt" else "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"
    for size in range(maximum, minimum-1, -1):
        font=ImageFont.truetype(p,size,index=0 if os.name=="nt" else 1)
        if font.getlength(value)<=HEADER_WIDTH:
            return size
    raise ValueError("Fixed chapter/header text too long")


def write_ass(path,cues,title,chapter,episode,duration):
    header=f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Narration,Noto Sans CJK KR,{CAPTION_SIZE},&H0058DEFF,&H00FFFFFF,&H000A0A0A,&H000A0A0A,-1,0,0,0,100,100,0,0,1,3,0,4,95,800,0,1
Style: Title,Noto Sans CJK KR,52,&H00EBF9FF,&H00EBF9FF,&H00131517,&H00131517,-1,0,0,0,100,100,0,0,1,1,0,7,95,95,0,1
Style: Chapter,Noto Sans CJK KR,72,&H0061D2FF,&H0061D2FF,&H00131517,&H00131517,-1,0,0,0,100,100,0,0,1,1,0,7,95,95,0,1
Style: Brand,Noto Sans CJK KR,30,&H00B1D5F3,&H00B1D5F3,&H00131517,&H00131517,0,0,0,0,100,100,0,0,1,1,0,4,183,95,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    chapter=display_chapter(chapter)
    title_size=header_size(title,TITLE_SIZE)
    chapter_size=header_size(chapter,CHAPTER_SIZE)
    lines=[
        f"Dialogue: 1,0:00:00.00,{ass_time(duration)},Title,,0,0,0,,{{\\an7\\pos(95,45)\\fs{title_size}}}{ass_safe(title)}",
        f"Dialogue: 1,0:00:00.00,{ass_time(duration)},Chapter,,0,0,0,,{{\\an7\\pos(95,129)\\fs{chapter_size}}}{ass_safe(chapter)}",
        f"Dialogue: 1,0:00:00.00,{ass_time(duration)},Chapter,,0,0,0,,{{\\an7\\pos(95,225)\\bord0\\shad0\\p1\\fad(300,0)}}m 0 0 l 175 0 175 4 0 4{{\\p0}}",
        f"Dialogue: 1,0:00:00.00,{ass_time(duration)},Brand,,0,0,0,,{{\\an4\\pos(185,998)}}인생의 후반전 - 삶의 지혜 제{episode}화",
    ]
    for a,b,phrase in cues:
        if phrase.count(r"\N") >= CAPTION_LINES:
            raise ValueError("Too many subtitle lines")
        lines.append(f"Dialogue: 0,{ass_time(a)},{ass_time(b)},Narration,,0,0,0,,{{\\an4\\pos(88,580)}}{phrase}")
    path.write_text(header+"\n".join(lines)+"\n",encoding="utf-8")


def backdrop(path,item,key=None):
    assets=json.loads((Path(__file__).parent/"assets"/"topic_backdrops_r5.json").read_text(encoding="ascii"))
    if key not in assets: raise ValueError("Missing licensed and described chapter image")
    path.write_bytes(base64.b64decode(assets[key],validate=True))
