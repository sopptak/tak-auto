"""Localized R5 visual hierarchy and sentence karaoke; supports unspaced CJK text."""
import base64
from bisect import bisect_left
from io import BytesIO
import json
import os
from pathlib import Path
import re
from PIL import Image, ImageDraw, ImageFont, ImageOps

LANGUAGE = "en"
WIDTH, LINES, BODY_SIZE = 1000, 3, 72
BRAND = {
    "ja": "人生の後半戦 - 生きる知恵 第{episode}話",
    "zh_TW": "人生下半場 - 生活智慧 第{episode}集",
    "en": "The Second Half of Life - Timeless Wisdom | Episode {episode}",
    "es": "La Segunda Mitad de la Vida - Sabiduría para Vivir | Episodio {episode}",
    "hi": "जीवन का दूसरा अध्याय - जीवन की सीख | भाग {episode}",
    "id": 'Paruh Kedua Kehidupan - Kebijaksanaan Hidup | Episode {episode}',
    "pt": 'A Segunda Metade da Vida - Sabedoria para Viver | Episódio {episode}',
    "de": 'Die zweite Lebenshälfte - Lebensweisheit | Folge {episode}',
    "bn": 'জীবনের দ্বিতীয় অধ্যায় - জীবনের প্রজ্ঞা | পর্ব {episode}',
    "vi": 'Nửa Sau Cuộc Đời - Trí Tuệ Sống | Tập {episode}',
    "fr": 'La seconde moitié de la vie - Sagesse de vivre | Épisode {episode}',
    "ta": 'வாழ்க்கையின் இரண்டாம் பாதி - வாழ்வின் ஞானம் | பகுதி {episode}',
    "ar": "النصف الثاني من الحياة - حكمة الحياة | الحلقة {episode}",
    "th": "ครึ่งหลังของชีวิต - ปัญญาในการดำเนินชีวิต | ตอนที่ {episode}",
}
CAPTIONS = {
    "ar": {"schopenhauer": "آرثر شوبنهاور · فيلسوف حكمة الحياة", "money": "كوينتن ماسيس · الصراف وزوجته", "family": "يان ستين · الموسيقى العائلية", "giving": "فنسنت فان غوخ · السامري الصالح", "plans": "يوهانس فيرمير · امرأة تكتب رسالة", "anger": "يان ستين · خلاف حول لعبة الورق"},
    "th": {"schopenhauer": "อาร์เทอร์ โชเพนเฮาเออร์ · นักปรัชญาแห่งชีวิต", "money": "เควนติน มัสซีส์ · คนแลกเงินกับภรรยา", "family": "ยาน สตีน · ดนตรีในครอบครัว", "giving": "วินเซนต์ แวน โก๊ะ · ผู้ช่วยเหลือคนบาดเจ็บ", "plans": "โยฮันเนส เฟอร์เมียร์ · หญิงเขียนจดหมาย", "anger": "ยาน สตีน · การโต้เถียงขณะเล่นไพ่"},
    "hi": {
        "schopenhauer": "आर्थर शोपेनहावर - जीवन के चिंतक",
        "money": "क्विंटन मैसिस - पैसे गिनता दंपती",
        "family": "यान स्टीन - परिवार का संगीत",
        "giving": "विन्सेंट वैन गॉग - घायल की सहायता",
        "plans": "योहान्स वर्मीर - पत्र लिखती महिला",
        "anger": "यान स्टीन - ताश के खेल पर विवाद",
    },
    "ja": {
        "schopenhauer": "ショーペンハウアー · 人生の知恵を探求した哲学者",
        "money": "クエンティン・マサイス · 金を数える夫婦",
        "family": "ヤン・ステーン · 音楽を楽しむ家族",
        "giving": "ファン・ゴッホ · 傷ついた人を助けるサマリア人",
        "plans": "フェルメール · 手紙を書く女性",
        "anger": "ヤン・ステーン · カード遊びの争い",
    },
    "zh_TW": {
        "schopenhauer": "叔本華 · 探索人生智慧的哲學家",
        "money": "昆廷·馬西斯 · 清點錢財的夫婦",
        "family": "揚·斯特恩 · 一起享受音樂的家人",
        "giving": "梵谷 · 援助傷者的善良撒馬利亞人",
        "plans": "維梅爾 · 將思緒寫成文字的女子",
        "anger": "揚·斯特恩 · 牌桌上的爭執",
    },
    "en": {
        "schopenhauer": "Arthur Schopenhauer · Philosopher of the art of living",
        "money": "Quinten Massys · The Moneylender and His Wife",
        "family": "Jan Steen · The Family Concert",
        "giving": "Vincent van Gogh · The Good Samaritan",
        "plans": "Johannes Vermeer · A Lady Writing",
        "anger": "Jan Steen · Argument over a Card Game",
    },
    "es": {
        "schopenhauer": "Arthur Schopenhauer · Filósofo de la sabiduría de vida",
        "money": "Quentin Massys · El prestamista y su mujer",
        "family": "Jan Steen · Concierto familiar",
        "giving": "Vincent van Gogh · El buen samaritano",
        "plans": "Johannes Vermeer · Dama escribiendo",
        "anger": "Jan Steen · Discusión durante un juego de cartas",
    },
    "id": {'schopenhauer': 'Arthur Schopenhauer · Filsuf kebijaksanaan hidup', 'money': 'Quinten Massys · Penukar uang dan istrinya', 'family': 'Jan Steen · Konser keluarga', 'giving': 'Vincent van Gogh · Orang Samaria yang baik', 'plans': 'Johannes Vermeer · Wanita menulis surat', 'anger': 'Jan Steen · Perselisihan saat bermain kartu'},
    "pt": {'schopenhauer': 'Arthur Schopenhauer · Filósofo da arte de viver', 'money': 'Quinten Massys · O cambista e sua mulher', 'family': 'Jan Steen · Concerto em família', 'giving': 'Vincent van Gogh · O bom samaritano', 'plans': 'Johannes Vermeer · Mulher escrevendo uma carta', 'anger': 'Jan Steen · Discussão durante um jogo de cartas'},
    "de": {'schopenhauer': 'Arthur Schopenhauer · Philosoph der Lebenskunst', 'money': 'Quinten Massys · Der Geldwechsler und seine Frau', 'family': 'Jan Steen · Familienkonzert', 'giving': 'Vincent van Gogh · Der barmherzige Samariter', 'plans': 'Johannes Vermeer · Briefschreibende Frau', 'anger': 'Jan Steen · Streit beim Kartenspiel'},
    "bn": {'schopenhauer': 'Arthur Schopenhauer · জীবনের প্রজ্ঞার দার্শনিক', 'money': 'Quinten Massys · মুদ্রা গণনায় দম্পতি', 'family': 'Jan Steen · পরিবারের সংগীত', 'giving': 'Vincent van Gogh · আহতকে সাহায্য', 'plans': 'Johannes Vermeer · চিঠি লিখছেন এক নারী', 'anger': 'Jan Steen · তাস খেলা নিয়ে বিবাদ'},
    "vi": {'schopenhauer': 'Arthur Schopenhauer · Triết gia về nghệ thuật sống', 'money': 'Quinten Massys · Người đổi tiền và vợ', 'family': 'Jan Steen · Buổi hòa nhạc gia đình', 'giving': 'Vincent van Gogh · Người Samari nhân hậu', 'plans': 'Johannes Vermeer · Người phụ nữ viết thư', 'anger': 'Jan Steen · Tranh cãi khi chơi bài'},
    "fr": {'schopenhauer': 'Arthur Schopenhauer · Philosophe de l’art de vivre', 'money': 'Quinten Massys · Le prêteur et sa femme', 'family': 'Jan Steen · Concert familial', 'giving': 'Vincent van Gogh · Le Bon Samaritain', 'plans': 'Johannes Vermeer · Femme écrivant une lettre', 'anger': 'Jan Steen · Dispute au jeu de cartes'},
    "ta": {'schopenhauer': 'Arthur Schopenhauer · வாழ்வின் ஞானத்தை ஆராய்ந்த தத்துவஞானி', 'money': 'Quinten Massys · பணம் எண்ணும் தம்பதியர்', 'family': 'Jan Steen · குடும்ப இசை நிகழ்ச்சி', 'giving': 'Vincent van Gogh · காயமுற்றவருக்கு உதவி', 'plans': 'Johannes Vermeer · கடிதம் எழுதும் பெண்', 'anger': 'Jan Steen · சீட்டாட்டத்தில் தகராறு'},
}


def font(size, serif=True):
    if LANGUAGE in ("ar", "th"):
        if os.name == "nt":
            raise RuntimeError("RTL/Thai renderer requires verified Noto fonts and shaping")
        from PIL import features
        if not features.check("raqm"):
            raise RuntimeError("Arabic/Thai requires Raqm shaping")
        family = ("NaskhArabic" if serif else "SansArabic") if LANGUAGE == "ar" else ("SerifThai" if serif else "SansThai")
        return ImageFont.truetype(f"/usr/share/fonts/truetype/noto/Noto{family}-Bold.ttf", size, layout_engine=ImageFont.Layout.RAQM)
    if LANGUAGE in ("bn","ta"):
        if os.name == "nt":
            return ImageFont.truetype("C:/Windows/Fonts/Nirmala.ttc", size, index=0)
        family = "Serif" if serif else "Sans"
        script = {"bn":"Bengali", "ta":"Tamil"}[LANGUAGE]
        return ImageFont.truetype(f"/usr/share/fonts/truetype/noto/Noto{family}{script}-Bold.ttf", size)
    if LANGUAGE in ("id","pt","de","vi","fr"):
        if os.name == "nt":
            return ImageFont.truetype("C:/Windows/Fonts/" + ("georgiab.ttf" if serif else "arialbd.ttf"), size)
        family = "Serif" if serif else "Sans"
        return ImageFont.truetype(f"/usr/share/fonts/truetype/noto/Noto{family}-Bold.ttf", size)
    if LANGUAGE == "hi":
        if os.name == "nt":
            return ImageFont.truetype("C:/Windows/Fonts/Nirmala.ttc", size, index=0)
        family = "Serif" if serif else "Sans"
        return ImageFont.truetype(f"/usr/share/fonts/truetype/noto/Noto{family}Devanagari-Bold.ttf", size)
    if os.name == "nt":
        path = {"ja":"meiryo.ttc", "zh_TW":"msjh.ttc", "en":"georgia.ttf", "es":"georgia.ttf"}[LANGUAGE]
        if not serif and LANGUAGE in ("en","es"):
            path = "arialbd.ttf"
        return ImageFont.truetype("C:/Windows/Fonts/" + path, size)
    index = 3 if LANGUAGE == "zh_TW" else 0
    family = "Serif" if serif else "Sans"
    return ImageFont.truetype(f"/usr/share/fonts/opentype/noto/Noto{family}CJK-Bold.ttc", size, index=index)


def cjk():
    return LANGUAGE in ("ja", "zh_TW")


def tokens(value):
    # CJK text normally has no separating spaces. Never discard a whole sentence
    # because its first token is too long.
    if cjk():
        return list(value)
    if LANGUAGE == "th":
        # Dictionary word boundaries preserve Thai combining marks and clusters.
        from pythainlp.tokenize import word_tokenize
        parts = word_tokenize(value, engine="newmm", keep_whitespace=True)
        if "".join(parts) != value:
            raise ValueError("Thai tokenizer changed source text")
        return parts
    return re.findall(r"\s*\S+|\s+$", value)


def wrap(units, f):
    out, line, n = [], "", 1
    for i, unit in enumerate(units):
        value=unit[2]
        if i and not cjk() and (LANGUAGE != "th" or unit[0] > units[i-1][1]):
            value=" "+value
        first=True
        for piece in tokens(value):
            if line and f.getlength(line+piece)>WIDTH:
                piece=piece.lstrip()
                line=piece
                n+=1
                sep=r"\N"
            else:
                if not line:
                    piece=piece.lstrip()
                sep=""
                line+=piece
            if LANGUAGE in ("ar", "th") and f.getlength(line)>WIDTH:
                raise ValueError("Localized word exceeds caption width")
            if piece:
                out.append((i,first,sep,piece))
                first=False
    return n,out


def sentence_units(source,f):
    # Complete sentence boundaries, including Japanese/Chinese punctuation
    # with no following space and Western quoted sentence endings.
    pattern=r".+?(?:[।॥。！？؟]+[”’」』\x22']*|[.!?…]+[”’」』\x22']*(?=\s|$)|$)"
    units=[]
    for match in re.finditer(pattern,source):
        raw=match.group()
        value=raw.strip()
        if not value:
            continue
        a=match.start()+len(raw)-len(raw.lstrip())
        b=a+len(value)
        if wrap([(a,b,value)],f)[0]<=LINES:
            units.append((a,b,value)); continue
        # Prefer a clause boundary; use character/word boundaries only if a
        # single unusually long clause cannot fit on a readable page.
        start=a
        while start<b:
            best=start
            preferred=None
            ends = range(start+1,b+1)
            if LANGUAGE == "th":
                end = start
                thai_ends = []
                for piece in tokens(source[start:b]):
                    end += len(piece)
                    thai_ends.append(end)
                ends = thai_ends
            for k in ends:
                if k<b and not cjk() and LANGUAGE != "th" and not (source[k].isspace() or source[k-1] in ",;:—،؛"):
                    continue
                if wrap([(start,k,source[start:k].strip())],f)[0]>LINES:
                    break
                best=k
                if source[k-1] in ",;:，；、：،؛":
                    preferred=k
            if best<=start:
                raise ValueError("Unfit text")
            stop=preferred if preferred and preferred-start>(best-start)//2 and best<b else best
            chunk=source[start:stop].strip()
            if chunk:
                offset=start+len(source[start:stop])-len(source[start:stop].lstrip())
                units.append((offset,offset+len(chunk),chunk))
            start=stop
            while start<b and source[start].isspace():
                start+=1
    compact=lambda s:re.sub(r"\s+","",s)
    if compact("".join(x[2] for x in units))!=compact(source):
        raise ValueError("Caption source coverage")
    return units


def safe(s):
    return s.replace("\\","").replace("{","(").replace("}",")")


def caption_rows(text,boundaries,duration):
    source=re.sub(r"\s+"," ",text).strip()
    f=font(BODY_SIZE)
    units=sentence_units(source,f)
    anchors=[]
    cursor=0
    for event in boundaries:
        word=event["text"].strip()
        if not word:
            continue
        pos=source.find(word,cursor)
        when=float(event["offset"])/10_000_000
        if pos<0 or pos-cursor>120 or when>=duration:
            continue
        if anchors and when<anchors[-1][1]:
            continue
        anchors.append((pos,when))
        cursor=pos+len(word)
    if not anchors:
        raise ValueError("No speech boundary match")
    # Refuse a long unanchored stretch rather than invent a synchronization.
    all_anchors=[(0,0.0)]+anchors+[(len(source),duration)]
    if max(b[0]-a[0] for a,b in zip(all_anchors,all_anchors[1:])) > (145 if cjk() or LANGUAGE == "th" else 240):
        raise ValueError("Insufficient speech boundary coverage")
    positions=[p for p,_ in anchors]
    def start_at(pos):
        idx=bisect_left(positions,pos)
        if idx<len(anchors) and anchors[idx][0]==pos:
            return anchors[idx][1]
        left=anchors[idx-1] if idx else (0,0.0)
        right=anchors[idx] if idx<len(anchors) else (len(source),duration)
        return max(0.0,min(duration-.01,left[1]+(right[1]-left[1])*(pos-left[0])/max(1,right[0]-left[0])))
    pages=[]; page=[]
    for unit in units:
        if page and wrap(page+[unit],f)[0]>LINES:
            pages.append(page); page=[]
        page.append(unit)
    if page:
        pages.append(page)
    out=[]
    for idx,page in enumerate(pages):
        begins=[start_at(u[0]) for u in page]
        start=begins[0]
        stop=start_at(pages[idx+1][0][0]) if idx+1<len(pages) else duration
        if stop<=start:
            raise ValueError("Non-monotone subtitle timing")
        pieces=[]
        for i,first,sep,piece in wrap(page,f)[1]:
            tag=""
            if first:
                end=begins[i+1] if i+1<len(begins) else stop
                tag="{\\k%d}" % max(1,round((end-start)*100)-round((begins[i]-start)*100))
            pieces.append(sep+tag+safe(piece))
        out.append((start,stop,"".join(pieces)))
    return out


def ass_time(seconds):
    cs=max(0,round(seconds*100))
    return f"{cs//360000}:{cs//6000%60:02}:{cs//100%60:02}.{cs%100:02}"


def display_title(item):
    return next(line[2:].strip() for line in item["script"].splitlines() if line.startswith("# "))


def fit(draw,value,size,width,serif=False,max_height=None):
    while size>=20:
        f=font(size,serif)
        if draw.textlength(value,font=f)<=width and (max_height is None or draw.textbbox((0,0),value,font=f)[3]<=max_height):
            return f
        size-=1
    raise ValueError("Header does not fit")


def backdrop(path,item,key,chapter,assets_path=None,*,panel=None):
    if panel is None:
        assets=json.loads((assets_path or (Path(__file__).parent/"assets"/"topic_backdrops_r5.json")).read_text(encoding="ascii"))
        if key not in CAPTIONS[LANGUAGE] or key not in assets:
            raise ValueError("Unknown licensed image")
        art=Image.open(BytesIO(base64.b64decode(assets[key],validate=True))).convert("RGB")
    else:
        art = panel
    if art.size!=(1920,1080):
        raise ValueError("Unexpected backdrop dimensions")
    d=ImageDraw.Draw(art)
    # Remove the Korean description and prior logo without touching the artwork.
    if panel is None:
        d.rectangle((1140,850,1825,915),fill="#171411")
    d.rectangle((91,957,175,1040),fill="#171411")
    logo=Image.open(BytesIO(base64.b64decode(item["logo_b64"],validate=True))).convert("RGB")
    logo=ImageOps.fit(logo,(72,72),Image.Resampling.LANCZOS)
    mask=Image.new("L",(72,72),0)
    ImageDraw.Draw(mask).ellipse((0,0,71,71),fill=255)
    art.paste(logo,(95,962),mask)
    t=display_title(item)
    d.text((95,45),t,font=fit(d,t,52,1700),fill="#fff9eb")
    d.text((95,132),chapter,font=fit(d,chapter,72,1700,max_height=82),fill="#ffd261")
    d.rectangle((95,225,270,229),fill="#ffd261")
    if panel is None:
        cap=CAPTIONS[LANGUAGE][key]
        d.text((1485,866),cap,font=fit(d,cap,28,680),anchor="mt",fill="#e0c79c")
    brand=BRAND[LANGUAGE].format(episode=int(item["episode"]))
    d.text((185,998),brand,font=fit(d,brand,30,1550),anchor="lm",fill="#e0c79c")
    art.save(path,quality=90)


def write_ass(path,cues):
    family={"ar":"Noto Naskh Arabic", "th":"Noto Serif Thai", "hi":"Noto Serif Devanagari", "bn":"Noto Serif Bengali", "ta":"Noto Serif Tamil", "zh_TW":"Noto Serif CJK TC", "id":"Noto Serif", "pt":"Noto Serif", "de":"Noto Serif", "vi":"Noto Serif", "fr":"Noto Serif"}.get(LANGUAGE,"Noto Serif CJK JP")
    header=f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Narration,{family},{BODY_SIZE},&H0058DEFF,&H00FFFFFF,&H000A0A0A,&H000A0A0A,-1,0,0,0,100,100,0,0,1,3,0,4,95,800,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    # Logical-order Arabic is shaped by libass/FriBidi. Keep the right edge of the left subtitle panel fixed.
    positioning = r"{\an6\pos(1088,580)}" if LANGUAGE == "ar" else r"{\an4\pos(88,580)}"
    lines=[f"Dialogue: 0,{ass_time(a)},{ass_time(b)},Narration,,0,0,0,,{positioning}{p}" for a,b,p in cues]
    path.write_text(header+"\n".join(lines)+"\n",encoding="utf-8")
