"""Build data/transcript.json from the two meeting transcripts.

Transcript 1 (Sembly export, speaker-labelled) covers RMA only.
Transcript 2 (WebVTT, no speakers) covers the whole meeting including reship.
The app needs time-stamped, speaker-attributed segments it can quote.
"""
import json
import re
from pathlib import Path

SRC1 = Path(r"C:\Users\Ian\AppData\Local\Temp\opencode\transcript.txt")
SRC2 = Path(r"C:\Users\Ian\AppData\Local\Temp\opencode\transcript2.txt")
OUT = Path(__file__).parent / "data" / "transcript.json"


def parse_sembly(text: str):
    """'Name • 00:12' header lines followed by text, with 'Sembly AI n / 72' page marks."""
    segments = []
    lines = text.splitlines()
    header = re.compile(r"^([A-Z][A-Za-z.'\- ]{2,40})\s*[•\u2022]\s*(\d{1,2}:\d{2}(?::\d{2})?)\s*$")
    i = 0
    current = None
    buf = []
    while i < len(lines):
        line = lines[i].strip()
        if line.startswith("Sembly AI"):
            i += 1
            continue
        m = header.match(line)
        if m:
            if current:
                current["text"] = " ".join(buf).strip()
                if current["text"]:
                    segments.append(current)
            name = m.group(1).strip()
            stamp = m.group(2)
            parts = [int(p) for p in stamp.split(":")]
            secs = parts[0] * 60 + parts[1] if len(parts) == 2 else parts[0] * 3600 + parts[1] * 60 + parts[2]
            current = {"t": secs, "speaker": name}
            buf = []
        elif line and current:
            buf.append(line)
        i += 1
    if current:
        current["text"] = " ".join(buf).strip()
        if current["text"]:
            segments.append(current)
    return segments


def parse_vtt(text: str):
    """Malformed VTT from the export: header lines sometimes duplicated, some cues missing '-->'."""
    segments = []
    stamp = re.compile(r"^(\d{2}):(\d{2}):(\d{2})(?:\.\d+)?")
    for raw in text.splitlines():
        line = raw.strip()
        m = stamp.match(line)
        if m:
            secs = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
            seg = {"t": secs, "speaker": "", "text": ""}
            segments.append(seg)
            # the export repeats the timestamp inside some cues; drop it so the
            # text reads as speech
            rest = line[m.end():]
            rest = re.sub(r"^\s*(?:-->)?\s*(?:\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?)?\s*", "", rest)
            if rest:
                seg["text"] = rest
            continue
        if not line or not segments:
            continue
        line = re.sub(r"\b\d{2}:\d{2}:\d{2}\.\d{3}\b", "", line).strip()
        if not line:
            continue
        if segments[-1]["text"]:
            segments[-1]["text"] += " " + line
        else:
            segments[-1]["text"] = line
    return [s for s in segments if len(s["text"].split()) >= 3]


def main():
    rma = parse_sembly(SRC1.read_text(encoding="utf-8"))
    full = parse_vtt(SRC2.read_text(encoding="utf-8"))
    payload = {
        "meeting": "Sales module party (RMA and reship)",
        "date": "2026-11-26",
        "duration_seconds": 14151,
        "sources": [
            {
                "id": "rma",
                "label": "RMA walkthrough (speaker-labelled)",
                "segments": rma,
            },
            {
                "id": "full",
                "label": "Full meeting transcript",
                "segments": full,
            },
        ],
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    print(f"RMA segments: {len(rma)}  chars: {sum(len(s['text']) for s in rma):,}")
    print(f"Full segments: {len(full)}  chars: {sum(len(s['text']) for s in full):,}")
    print("speakers:", sorted({s["speaker"] for s in rma if s["speaker"]}))


if __name__ == "__main__":
    main()