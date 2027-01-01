#!/usr/bin/env python3
"""Parse AMI Meeting Corpus XML annotations into MeetMind search chunks.

Requires locally extracted ``words/`` and ``segments/`` directories from the
official AMI public manual annotations archive (CC BY 4.0):
https://groups.inf.ed.ac.uk/ami/AMICorpusAnnotations/ami_public_manual_1.6.2.zip

Downloaded AMI source files and the generated ``ami_corpus.json`` should stay
outside Git.
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.services.search_chunking import ChunkableSegment, build_search_chunks  # noqa: E402

DEFAULT_MEETINGS = ("ES2004a", "IS1009a", "TS3003a")
DEFAULT_EMBEDDING_VERSION = "nomic-embed-text-v1.5-d768-v1"


def parse_ami_meeting(annotations_dir: Path, meeting_code: str) -> list[dict[str, Any]]:
    words_dir = annotations_dir / "words"
    segs_dir = annotations_dir / "segments"
    all_turns: list[dict[str, Any]] = []

    for sp_letter in ("A", "B", "C", "D"):
        w_file = words_dir / f"{meeting_code}.{sp_letter}.words.xml"
        s_file = segs_dir / f"{meeting_code}.{sp_letter}.segments.xml"
        if not (w_file.exists() and s_file.exists()):
            raise FileNotFoundError(
                f"Missing AMI XML files for {meeting_code}.{sp_letter} under {annotations_dir}."
            )

        w_root = ET.parse(w_file).getroot()
        words_by_id: dict[str, tuple[float, float, str]] = {}
        order_ids: list[str] = []
        for elem in w_root:
            tag = elem.tag.split("}")[-1]
            wid = elem.attrib.get("{http://nite.sourceforge.net/}id")
            if not wid:
                continue
            order_ids.append(wid)
            if tag == "w":
                st = elem.attrib.get("starttime")
                en = elem.attrib.get("endtime")
                txt = (elem.text or "").strip()
                if st and en and txt:
                    words_by_id[wid] = (float(st), float(en), txt)
        pos_map = {wid: i for i, wid in enumerate(order_ids)}

        s_root = ET.parse(s_file).getroot()
        for seg in s_root:
            if seg.tag.split("}")[-1] != "segment":
                continue
            child = next((c for c in seg if c.tag.split("}")[-1] == "child"), None)
            if child is None:
                continue
            href = child.attrib.get("href", "")
            if "#id(" not in href:
                continue
            parts = href.split("id(")
            start_id = parts[1].split(")")[0]
            end_id = parts[2].split(")")[0] if len(parts) > 2 else start_id
            if start_id not in pos_map or end_id not in pos_map:
                continue
            i0, i1 = pos_map[start_id], pos_map[end_id]
            tokens: list[str] = []
            st_min: float | None = None
            en_max: float | None = None
            for wid in order_ids[i0 : i1 + 1]:
                if wid in words_by_id:
                    ws, we, wt = words_by_id[wid]
                    tokens.append(wt)
                    st_min = ws if st_min is None else min(st_min, ws)
                    en_max = we if en_max is None else max(en_max, we)
            if not tokens or st_min is None or en_max is None:
                continue
            text = " ".join(tokens)
            for punct in (" .", " ,", " ?", " !", " '"):
                text = text.replace(punct, punct.strip())
            all_turns.append(
                {
                    "meeting_code": meeting_code,
                    "speaker_label": f"Speaker {sp_letter}",
                    "start_ms": round(st_min * 1000),
                    "end_ms": round(max(st_min, en_max) * 1000),
                    "text": text,
                }
            )

    all_turns.sort(key=lambda t: (t["start_ms"], t["end_ms"], t["speaker_label"]))
    return all_turns


def build_corpus(
    annotations_dir: Path,
    meetings: tuple[str, ...],
    embedding_version: str,
) -> dict[str, Any]:
    corpus: dict[str, Any] = {}
    for code in meetings:
        turns = parse_ami_meeting(annotations_dir, code)
        ws = uuid.uuid4()
        tx = uuid.uuid4()
        sp_map = {lbl: uuid.uuid4() for lbl in ("Speaker A", "Speaker B", "Speaker C", "Speaker D")}
        chunkable = [
            ChunkableSegment(
                segment_id=uuid.uuid5(tx, str(i)),
                transcript_id=tx,
                workspace_id=ws,
                segment_index=i,
                start_ms=t["start_ms"],
                end_ms=t["end_ms"],
                display_text=t["text"],
                speaker_id=sp_map[t["speaker_label"]],
            )
            for i, t in enumerate(turns)
        ]
        drafts = build_search_chunks(
            chunkable,
            embedding_version=embedding_version,
            target_chars=800,
            max_chars=1200,
        )
        seg_sp = {str(uuid.uuid5(tx, str(i))): t["speaker_label"] for i, t in enumerate(turns)}
        chunks_out = [
            {
                "chunk_key": f"{code}:{d.chunk_index}",
                "meeting_code": code,
                "chunk_index": d.chunk_index,
                "start_ms": d.start_ms,
                "end_ms": d.end_ms,
                "speaker": seg_sp[str(d.primary_segment_id)],
                "content": d.content,
            }
            for d in drafts
        ]
        corpus[code] = {"turns": turns, "chunks": chunks_out}
        print(f"{code}: {len(turns)} turns -> {len(chunks_out)} chunks")
    return corpus


def main() -> int:
    parser = argparse.ArgumentParser(description="Parse AMI XML annotations into search chunks.")
    parser.add_argument(
        "--annotations-dir",
        type=Path,
        required=True,
        help="Path to extracted AMI annotations directory containing words/ and segments/.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Destination path for generated ami_corpus.json (keep outside Git).",
    )
    parser.add_argument(
        "--embedding-version",
        type=str,
        default=DEFAULT_EMBEDDING_VERSION,
        help="Embedding version string passed to chunk content hashing.",
    )
    parser.add_argument(
        "--meetings",
        nargs="+",
        default=list(DEFAULT_MEETINGS),
        help="AMI meeting IDs to parse (default: ES2004a IS1009a TS3003a).",
    )
    args = parser.parse_args()

    corpus = build_corpus(
        annotations_dir=args.annotations_dir.expanduser().resolve(),
        meetings=tuple(args.meetings),
        embedding_version=args.embedding_version,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(corpus, indent=2), encoding="utf-8")
    print(f"WROTE {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
