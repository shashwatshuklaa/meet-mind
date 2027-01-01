from __future__ import annotations

import uuid

import pytest

from app.services.search_chunking import (
    ChunkableSegment,
    build_search_chunks,
    compute_chunk_content_hash,
    compute_transcript_source_digest,
)

_WS = uuid.uuid4()
_TX = uuid.uuid4()


def _seg(
    idx: int,
    text: str,
    *,
    start_ms: int | None = None,
    end_ms: int | None = None,
    channel: int | None = None,
    speaker_id: uuid.UUID | None = None,
) -> ChunkableSegment:
    s = start_ms if start_ms is not None else idx * 2000
    e = end_ms if end_ms is not None else s + 1500
    return ChunkableSegment(
        segment_id=uuid.uuid4(),
        transcript_id=_TX,
        workspace_id=_WS,
        segment_index=idx,
        start_ms=s,
        end_ms=e,
        display_text=text,
        channel=channel,
        speaker_id=speaker_id,
    )


def test_chunking_packs_to_target_and_respects_hard_max() -> None:
    sp = uuid.uuid4()
    segs = [
        _seg(0, "a" * 500, speaker_id=sp, start_ms=0, end_ms=1000),
        _seg(1, "b" * 350, speaker_id=sp, start_ms=1200, end_ms=2200),
        _seg(2, "c" * 200, speaker_id=sp, start_ms=2400, end_ms=3400),
        _seg(3, "d" * 600, speaker_id=sp, start_ms=3600, end_ms=4600),
    ]
    drafts = build_search_chunks(segs, embedding_version="v1", target_chars=800, max_chars=1200)
    # seg0 (500) + seg1 (350) = 851 (packed near target 800, <= max 1200);
    # seg2 starts chunk 1 because chunk 0 >= target_chars;
    # seg3 (600) fits in chunk 1 (200 + 1 + 600 = 801 <= 1200).
    assert len(drafts) == 2
    assert len(drafts[0].content) == 851
    assert len(drafts[1].content) == 801
    assert drafts[0].start_ms == 0 and drafts[0].end_ms == 2200
    assert drafts[1].start_ms == 2400 and drafts[1].end_ms == 4600
    assert drafts[0].primary_segment_id == segs[0].segment_id
    assert drafts[0].segment_ids == (segs[0].segment_id, segs[1].segment_id)
    assert drafts[1].primary_segment_id == segs[2].segment_id
    assert drafts[1].segment_ids == (segs[2].segment_id, segs[3].segment_id)
    for draft in drafts:
        assert len(draft.content) <= 1200
        assert draft.primary_segment_id in draft.segment_ids


def test_chunking_splits_when_next_segment_would_exceed_max_chars() -> None:
    sp = uuid.uuid4()
    segs = [
        _seg(0, "x" * 700, speaker_id=sp, start_ms=0, end_ms=1000),
        _seg(1, "y" * 550, speaker_id=sp, start_ms=1100, end_ms=2000),
    ]
    drafts = build_search_chunks(segs, embedding_version="v1", target_chars=800, max_chars=1200)
    assert len(drafts) == 2
    assert drafts[0].content == "x" * 700
    assert drafts[1].content == "y" * 550


def test_chunking_splits_on_speaker_channel_and_pause_boundaries() -> None:
    sp1 = uuid.uuid4()
    sp2 = uuid.uuid4()
    segs = [
        _seg(0, "Hello everyone.", start_ms=0, end_ms=1000, channel=0, speaker_id=sp1),
        _seg(1, "Thanks for joining.", start_ms=1200, end_ms=2200, channel=0, speaker_id=sp1),
        # Speaker change
        _seg(2, "Happy to be here.", start_ms=2400, end_ms=3400, channel=0, speaker_id=sp2),
        # Channel change (same speaker id edge case)
        _seg(3, "Checking stereo right.", start_ms=3500, end_ms=4500, channel=1, speaker_id=sp2),
        # Meaningful pause (> 3000 ms)
        _seg(4, "Moving to next topic.", start_ms=8000, end_ms=9500, channel=1, speaker_id=sp2),
    ]
    drafts = build_search_chunks(segs, embedding_version="v1", pause_threshold_ms=3000)
    assert len(drafts) == 4
    assert drafts[0].segment_ids == (segs[0].segment_id, segs[1].segment_id)
    assert drafts[1].segment_ids == (segs[2].segment_id,)
    assert drafts[2].segment_ids == (segs[3].segment_id,)
    assert drafts[3].segment_ids == (segs[4].segment_id,)
    assert [d.chunk_index for d in drafts] == [0, 1, 2, 3]


def test_chunking_splits_oversized_single_segment_and_preserves_provenance() -> None:
    sentence = "We reviewed the deployment checklist carefully and confirmed all backups exist. "
    big_text = sentence * 25  # ~2000 chars
    seg = _seg(0, big_text, start_ms=5000, end_ms=25000)

    drafts = build_search_chunks([seg], embedding_version="v1", target_chars=800, max_chars=1200)
    assert len(drafts) >= 2
    for draft in drafts:
        assert 0 < len(draft.content) <= 1200
        assert draft.primary_segment_id == seg.segment_id
        assert draft.segment_ids == (seg.segment_id,)
        assert draft.start_ms == 5000
        assert draft.end_ms == 25000
    assert " ".join(d.content for d in drafts) == " ".join(big_text.split())

    # Unbroken single token longer than max_chars still splits strictly <= max_chars.
    blob = _seg(1, "Z" * 2600, start_ms=26000, end_ms=27000)
    blob_drafts = build_search_chunks([blob], embedding_version="v1", max_chars=1200)
    assert [len(d.content) for d in blob_drafts] == [1200, 1200, 200]
    assert all(d.primary_segment_id == blob.segment_id for d in blob_drafts)


def test_chunking_skips_empty_is_deterministic_and_hashes_include_version() -> None:
    s0 = _seg(0, "   ", start_ms=0, end_ms=500)
    s1 = _seg(1, "We   confirmed   PostgreSQL 16.", start_ms=1000, end_ms=3000)
    s2 = _seg(2, "\n\t", start_ms=3100, end_ms=3200)

    # Shuffled input produces identical deterministic output.
    a = build_search_chunks([s2, s1, s0], embedding_version="v1")
    b = build_search_chunks([s0, s1, s2], embedding_version="v1")
    assert a == b
    assert len(a) == 1
    assert a[0].content == "We confirmed PostgreSQL 16."
    assert a[0].primary_segment_id == s1.segment_id
    assert a[0].segment_ids == (s1.segment_id,)

    # Different embedding version produces distinct content hash.
    c = build_search_chunks([s1], embedding_version="v2")
    assert c[0].content_hash != a[0].content_hash
    assert a[0].content_hash == compute_chunk_content_hash(
        content="We confirmed PostgreSQL 16.",
        embedding_version="v1",
    )

    # Only whitespace segments produce zero chunks.
    assert build_search_chunks([s0, s2], embedding_version="v1") == []


def test_source_digest_reflects_text_order_and_speaker_changes() -> None:
    sp1 = uuid.uuid4()
    sp2 = uuid.uuid4()
    base = _seg(0, "Ship beta Friday.", speaker_id=sp1)
    same = ChunkableSegment(**{**base.__dict__})
    changed_text = ChunkableSegment(**{**base.__dict__, "display_text": "Ship beta Monday."})
    changed_speaker = ChunkableSegment(**{**base.__dict__, "speaker_id": sp2})

    assert compute_transcript_source_digest([base]) == compute_transcript_source_digest([same])
    assert compute_transcript_source_digest([base]) != compute_transcript_source_digest(
        [changed_text]
    )
    assert compute_transcript_source_digest([base]) != compute_transcript_source_digest(
        [changed_speaker]
    )


def test_chunking_rejects_invalid_bounds() -> None:
    with pytest.raises(ValueError):
        build_search_chunks([], embedding_version="v1", target_chars=0)
    with pytest.raises(ValueError):
        build_search_chunks([], embedding_version="v1", target_chars=900, max_chars=800)
    with pytest.raises(ValueError):
        build_search_chunks([], embedding_version="v1", pause_threshold_ms=-1)
