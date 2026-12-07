from __future__ import annotations

import bisect
import difflib

from supeiyin.subtitles.canonical import canonicalize_timing_text
from supeiyin.subtitles.models import (
    RawTiming,
    SourceAtom,
    TimedAtom,
    TimingMapping,
    TimingMappingError,
)
from supeiyin.subtitles.text_atoms import (
    _canonical_characters,
    _canonical_with_owner,
    source_atoms,
)


def map_timings(
    atoms: list[SourceAtom],
    timings: list[RawTiming],
    *,
    audio_duration_ms: int,
    minimum_confidence: float,
    maximum_unmatched_run: int = 32,
) -> tuple[list[TimedAtom], float]:
    mapping = _map_timings(
        atoms,
        timings,
        audio_duration_ms=audio_duration_ms,
        minimum_confidence=minimum_confidence,
        maximum_unmatched_run=maximum_unmatched_run,
    )
    return list(mapping.timed_atoms), mapping.confidence

def _missing_timing_windows(atoms, timings, source_owners, timing_owners,
                            matched_pairs, unmatched, duration):
    """Locate bounded repairs using whole observed anchors, never guessed times.

    Emit the largest holes first, in batches of at most sixteen. Revalidation
    after a batch can reveal the next holes; unrelated accepted anchors stay put.
    """
    import bisect

    if not matched_pairs or not unmatched or any(
        t.start_ms < 0 or t.end_ms <= t.start_ms or t.end_ms > duration for t in timings
    ) or any(a.start_ms > b.start_ms for a, b in zip(timings, timings[1:])):
        return []
    spans = {}
    for source_position, timing_position in matched_pairs:
        index = timing_owners[timing_position]
        atom = atoms[source_owners[source_position]]
        old = spans.get(index, (atom.source_start, atom.source_end))
        spans[index] = (min(old[0], atom.source_start), max(old[1], atom.source_end))
    positions = [s for s, _ in matched_pairs]
    runs = []
    for position in unmatched:
        if runs and position == runs[-1][-1] + 1:
            runs[-1].append(position)
        else:
            runs.append([position])
    windows = []
    for run in sorted(runs, key=lambda r: (-len(r), r[0])):
        before = bisect.bisect_left(positions, run[0]) - 1
        after = bisect.bisect_right(positions, run[-1])
        left = timing_owners[matched_pairs[max(0, before)][1]]
        right = timing_owners[matched_pairs[min(len(matched_pairs)-1, after)][1]]
        # Two seconds of observed context on each side, with whole source atoms.
        left_time, right_time = timings[left].start_ms - 2000, timings[right].end_ms + 2000
        while left > 0 and timings[left - 1].start_ms >= left_time:
            left -= 1
        while right + 1 < len(timings) and timings[right + 1].end_ms <= right_time:
            right += 1
        source_start = min(spans[i][0] for i in range(left, right+1) if i in spans)
        source_end = max(spans[i][1] for i in range(left, right+1) if i in spans)
        # Expand both coordinate systems together when an atom or anchor crosses
        # the proposed edge. Otherwise the merge would remove unrelated words.
        for _ in range(32):
            audio_start = timings[left].start_ms
            audio_end = max(t.end_ms for t in timings[left:right+1])
            old = (left, right, source_start, source_end)
            while left > 0 and (timings[left-1].end_ms > audio_start or
                    left-1 in spans and spans[left-1][1] > source_start):
                left -= 1
            while right+1 < len(timings) and (timings[right+1].start_ms < audio_end or
                    right+1 in spans and spans[right+1][0] < source_end):
                right += 1
            source_start = min(source_start, *(spans[i][0] for i in range(left,right+1) if i in spans))
            source_end = max(source_end, *(spans[i][1] for i in range(left,right+1) if i in spans))
            if old == (left, right, source_start, source_end):
                break
        else:
            continue
        if before < 0 or left == 0:
            source_start, audio_start = 0, 0
        if after == len(matched_pairs) or right == len(timings)-1:
            source_end, audio_end = atoms[-1].source_end, duration
        if not (0 <= audio_start < audio_end <= duration and audio_end-audio_start <= 60000):
            continue
        item = dict(sequence=1, source_start=source_start, source_end=source_end,
                    audio_start_ms=audio_start, audio_end_ms=audio_end)
        overlaps = [w for w in windows if
            w["audio_start_ms"] < audio_end and audio_start < w["audio_end_ms"] or
            w["source_start"] < source_end and source_start < w["source_end"]]
        if overlaps:
            merged = dict(item)
            for w in overlaps:
                for key in ("audio_start_ms", "source_start"):
                    merged[key] = min(merged[key], w[key])
                for key in ("audio_end_ms", "source_end"):
                    merged[key] = max(merged[key], w[key])
            if merged["audio_end_ms"]-merged["audio_start_ms"] > 60000:
                continue
            windows = [w for w in windows if w not in overlaps] + [merged]
        elif len(windows) < 16:
            windows.append(item)
    return sorted(windows, key=lambda w: w["source_start"])

def _map_timings(
    atoms: list[SourceAtom],
    timings: list[RawTiming],
    *,
    audio_duration_ms: int,
    minimum_confidence: float,
    maximum_unmatched_run: int = 32,
) -> TimingMapping:
    source_canonical, source_owners = _canonical_with_owner([atom.text for atom in atoms])
    timing_canonical, timing_owners = _canonical_with_owner([timing.text for timing in timings])
    if not source_canonical or not timing_canonical:
        raise TimingMappingError(
            "timing mapping confidence 0.0000 below required threshold",
            diagnostics={
                "failure_kind": "empty_canonical_input",
                "mapping_confidence": 0.0,
                "source_canonical_characters": len(source_canonical),
                "timing_canonical_characters": len(timing_canonical),
                "requires_audio_verification": True,
            },
        )
    atom_anchor_indexes: list[set[int]] = [set() for _ in atoms]
    matched_pairs = _windowed_monotonic_matching_pairs(
        source_canonical,
        timing_canonical,
    )
    matched_source_positions: set[int] = set()
    for source_position, timing_position in matched_pairs:
        atom_anchor_indexes[source_owners[source_position]].add(timing_owners[timing_position])
        matched_source_positions.add(source_position)

    def anchor_source_span(indexes: set[int]) -> tuple[int, int]:
        # A timing anchor may own many source atoms. Repairing its audio must
        # include that entire source span, not only the nearest atom.
        owners = [
            source_owners[source_position]
            for source_position, timing_position in matched_pairs
            if timing_owners[timing_position] in indexes
        ]
        if not owners:
            return 0, atoms[-1].source_end
        return atoms[min(owners)].source_start, atoms[max(owners)].source_end

    confidence = len(matched_source_positions) / len(source_canonical)
    unmatched_positions = [
        position
        for position in range(len(source_canonical))
        if position not in matched_source_positions
    ]
    first_unmatched = unmatched_positions[0] if unmatched_positions else None
    if confidence < minimum_confidence:
        source_audio_mismatch_likely = confidence < 0.5 and first_unmatched == 0
        raise TimingMappingError(
            f"timing mapping confidence {confidence:.4f} below required "
            f"{minimum_confidence:.4f}; first unmatched canonical source offset "
            f"{first_unmatched if first_unmatched is not None else '-'}",
            diagnostics={
                "failure_kind": "low_mapping_confidence",
                "mapping_confidence": confidence,
                "minimum_confidence": minimum_confidence,
                "repair_windows": _missing_timing_windows(
                    atoms, timings, source_owners, timing_owners, matched_pairs,
                    unmatched_positions, audio_duration_ms,
                ) if confidence >= 0.8 else [],
                "first_unmatched_canonical_offset": first_unmatched,
                "source_canonical_characters": len(source_canonical),
                "timing_canonical_characters": len(timing_canonical),
                "requires_audio_verification": True,
                "cause_candidates": (
                    [
                        "source_audio_mismatch",
                        "audio_content_unintelligible",
                        "algorithmic_alignment_ambiguity",
                    ]
                    if source_audio_mismatch_likely
                    else [
                        "algorithmic_alignment_ambiguity",
                        "normalization_difference",
                        "source_audio_mismatch",
                    ]
                ),
                "retry_same_input": True,
                "required_action": "",
            },
        )
    longest_unmatched_run = 0
    longest_unmatched_start: int | None = None
    current_unmatched_run = 0
    current_unmatched_start: int | None = None
    for position in range(len(source_canonical)):
        if position in matched_source_positions:
            current_unmatched_run = 0
            current_unmatched_start = None
            continue
        if current_unmatched_run == 0:
            current_unmatched_start = position
        current_unmatched_run += 1
        if current_unmatched_run > longest_unmatched_run:
            longest_unmatched_run = current_unmatched_run
            longest_unmatched_start = current_unmatched_start
    if longest_unmatched_run > maximum_unmatched_run:
        run_start = longest_unmatched_start if longest_unmatched_start is not None else 0
        run_end = min(len(source_canonical), run_start + longest_unmatched_run)
        left_pair = next(
            (pair for pair in reversed(matched_pairs) if pair[0] < run_start),
            None,
        )
        right_pair = next(
            (pair for pair in matched_pairs if pair[0] >= run_end),
            None,
        )
        first_atom = atoms[source_owners[run_start]]
        last_atom = atoms[source_owners[max(run_start, run_end - 1)]]
        repair_window = {
            "sequence": 1,
            "source_start": first_atom.source_start,
            "source_end": last_atom.source_end,
            "left_anchor_end_ms": (timings[timing_owners[left_pair[1]]].end_ms if left_pair else 0),
            "right_anchor_start_ms": (
                timings[timing_owners[right_pair[1]]].start_ms if right_pair else audio_duration_ms
            ),
            "context_source_start": anchor_source_span({timing_owners[left_pair[1]]})[0]
            if left_pair
            else 0,
            "context_source_end": anchor_source_span({timing_owners[right_pair[1]]})[1]
            if right_pair
            else atoms[-1].source_end,
            "context_audio_start_ms": timings[timing_owners[left_pair[1]]].start_ms
            if left_pair
            else 0,
            "context_audio_end_ms": timings[timing_owners[right_pair[1]]].end_ms
            if right_pair
            else audio_duration_ms,
        }
        raise TimingMappingError(
            "timing mapping contains a continuous unmatched source run "
            f"of {longest_unmatched_run} characters (maximum {maximum_unmatched_run}); "
            f"first unmatched canonical source offset "
            f"{first_unmatched if first_unmatched is not None else '-'}",
            diagnostics={
                "failure_kind": "continuous_unmatched_run",
                "mapping_confidence": confidence,
                "first_unmatched_canonical_offset": first_unmatched,
                "longest_unmatched_run": longest_unmatched_run,
                "maximum_unmatched_run": maximum_unmatched_run,
                "source_canonical_characters": len(source_canonical),
                "timing_canonical_characters": len(timing_canonical),
                "requires_audio_verification": True,
                "repair_window": repair_window,
                "cause_candidates": [
                    "localized_timing_gap_or_normalization",
                    "source_audio_mismatch",
                ],
            },
        )

    starts: list[int | None] = []
    ends: list[int | None] = []
    for indexes in atom_anchor_indexes:
        if indexes:
            starts.append(min(timings[index].start_ms for index in indexes))
            ends.append(max(timings[index].end_ms for index in indexes))
        else:
            starts.append(None)
            ends.append(None)

    timed_indexes = [index for index, start in enumerate(starts) if start is not None]
    if not timed_indexes:
        raise TimingMappingError(
            "timing mapping confidence is unusable: no timed source atoms",
            diagnostics={
                "failure_kind": "no_timed_source_atoms",
                "mapping_confidence": confidence,
                "requires_audio_verification": True,
            },
        )
    checked_gaps: set[tuple[int | None, int | None]] = set()
    for index in range(len(atoms)):
        if starts[index] is not None:
            continue
        # Interpolated atoms are not timing evidence. Use the original trusted
        # neighbors for every atom in the gap, including its repair context.
        position = bisect.bisect_left(timed_indexes, index)
        left = timed_indexes[position - 1] if position else None
        right = timed_indexes[position] if position < len(timed_indexes) else None
        left_time = int(ends[left]) if left is not None else 0
        right_time = int(starts[right]) if right is not None else audio_duration_ms
        missing_start = left + 1 if left is not None else 0
        missing_end = right if right is not None else len(atoms)
        left_position = atoms[left].source_end if left is not None else 0
        right_position = atoms[right].source_start if right is not None else atoms[-1].source_end
        span = max(1, right_position - left_position)
        gap_key = (left, right)
        infeasible = False
        if gap_key not in checked_gaps:
            checked_gaps.add(gap_key)
            for missing in atoms[missing_start:missing_end]:
                if not canonicalize_timing_text(missing.text):
                    continue
                proposed_start = round(
                    (right_time - left_time) * (missing.source_start - left_position) / span
                )
                proposed_end = round(
                    (right_time - left_time) * (missing.source_end - left_position) / span
                )
                if proposed_end <= proposed_start:
                    infeasible = True
                    break
        if infeasible:
            raise TimingMappingError(
                "timing mapping has missing source words with no available time "
                "at millisecond resolution",
                diagnostics={
                    "failure_kind": "unavailable_timing_gap",
                    "mapping_confidence": confidence,
                    "first_unmatched_canonical_offset": first_unmatched,
                    "longest_unmatched_run": longest_unmatched_run,
                    "available_duration_ms": right_time - left_time,
                    "requires_audio_verification": True,
                    "repair_window": {
                        "sequence": 1,
                        "source_start": atoms[missing_start].source_start,
                        "source_end": atoms[missing_end - 1].source_end,
                        "left_anchor_end_ms": left_time,
                        "right_anchor_start_ms": right_time,
                        "context_source_start": anchor_source_span(atom_anchor_indexes[left])[0]
                        if left is not None
                        else 0,
                        "context_source_end": anchor_source_span(atom_anchor_indexes[right])[1]
                        if right is not None
                        else atoms[-1].source_end,
                        "context_audio_start_ms": int(starts[left]) if left is not None else 0,
                        "context_audio_end_ms": int(ends[right])
                        if right is not None
                        else audio_duration_ms,
                    },
                },
            )
        start_ratio = max(0, atoms[index].source_start - left_position) / span
        end_ratio = max(0, atoms[index].source_end - left_position) / span
        starts[index] = left_time + round((right_time - left_time) * start_ratio)
        ends[index] = left_time + round((right_time - left_time) * end_ratio)

    result: list[TimedAtom] = []
    previous_start = 0
    for atom, start_value, end_value in zip(atoms, starts, ends, strict=True):
        start_ms = min(audio_duration_ms, max(previous_start, int(start_value or 0)))
        end_ms = min(audio_duration_ms, max(start_ms + 1, int(end_value or start_ms + 1)))
        result.append(TimedAtom(atom, start_ms, end_ms))
        previous_start = start_ms
    return TimingMapping(
        timed_atoms=tuple(result),
        confidence=confidence,
        longest_unmatched_run=longest_unmatched_run,
    )

def _windowed_monotonic_matching_pairs(
    source: str,
    timing: str,
) -> list[tuple[int, int]]:
    """Map canonical text through unique monotonic anchors and bounded gaps.

    Whole-document ``SequenceMatcher`` can attach a repeated paragraph to the
    wrong occurrence and has poor worst-case behavior on long scripts.  This
    routine first finds context-unique anchors, chooses their longest
    time-monotonic chain, and only runs character matching inside the bounded
    gaps between anchors.
    """
    if source == timing:
        return [(index, index) for index in range(len(source))]
    if not source or not timing:
        return []

    anchor_size = min(16, max(6, min(len(source), len(timing)) // 200))
    source_grams = _unique_gram_positions(source, anchor_size)
    timing_grams = _unique_gram_positions(timing, anchor_size)
    candidates = sorted(
        (source_position, timing_grams[gram])
        for gram, source_position in source_grams.items()
        if gram in timing_grams
    )
    chain = _longest_increasing_anchor_chain(candidates)
    spaced: list[tuple[int, int]] = []
    for source_position, timing_position in chain:
        if spaced and (
            source_position < spaced[-1][0] + anchor_size
            or timing_position < spaced[-1][1] + anchor_size
        ):
            continue
        spaced.append((source_position, timing_position))

    pairs: set[tuple[int, int]] = set()
    source_cursor = 0
    timing_cursor = 0
    for source_anchor, timing_anchor in spaced:
        pairs.update(
            _bounded_gap_matches(
                source,
                timing,
                source_cursor,
                source_anchor,
                timing_cursor,
                timing_anchor,
            )
        )
        for offset in range(anchor_size):
            pairs.add((source_anchor + offset, timing_anchor + offset))
        source_cursor = source_anchor + anchor_size
        timing_cursor = timing_anchor + anchor_size
    pairs.update(
        _bounded_gap_matches(
            source,
            timing,
            source_cursor,
            len(source),
            timing_cursor,
            len(timing),
        )
    )
    return sorted(pairs)

def _unique_gram_positions(text: str, size: int) -> dict[str, int]:
    positions: dict[str, int] = {}
    duplicates: set[str] = set()
    for index in range(max(0, len(text) - size + 1)):
        gram = text[index : index + size]
        if gram in positions:
            duplicates.add(gram)
        else:
            positions[gram] = index
    for gram in duplicates:
        positions.pop(gram, None)
    return positions

def _longest_increasing_anchor_chain(
    candidates: list[tuple[int, int]],
) -> list[tuple[int, int]]:
    if not candidates:
        return []
    tails: list[int] = []
    tail_indexes: list[int] = []
    previous = [-1] * len(candidates)
    for index, (_source_position, timing_position) in enumerate(candidates):
        slot = bisect.bisect_left(tails, timing_position)
        if slot == len(tails):
            tails.append(timing_position)
            tail_indexes.append(index)
        else:
            tails[slot] = timing_position
            tail_indexes[slot] = index
        if slot:
            previous[index] = tail_indexes[slot - 1]
    cursor = tail_indexes[-1]
    chain: list[tuple[int, int]] = []
    while cursor >= 0:
        chain.append(candidates[cursor])
        cursor = previous[cursor]
    chain.reverse()
    return chain

def _bounded_gap_matches(
    source: str,
    timing: str,
    source_start: int,
    source_end: int,
    timing_start: int,
    timing_end: int,
) -> set[tuple[int, int]]:
    source_length = max(0, source_end - source_start)
    timing_length = max(0, timing_end - timing_start)
    if not source_length or not timing_length:
        return set()
    maximum_window = 4096
    if max(source_length, timing_length) > maximum_window:
        # Long anchorless gaps are divided by monotonic position. This bounds
        # memory/time while preserving the direction of the audio timeline.
        windows = max(1, (max(source_length, timing_length) + maximum_window - 1) // maximum_window)
        result: set[tuple[int, int]] = set()
        for window in range(windows):
            local_source_start = source_start + round(source_length * window / windows)
            local_source_end = source_start + round(source_length * (window + 1) / windows)
            local_timing_start = timing_start + round(timing_length * window / windows)
            local_timing_end = timing_start + round(timing_length * (window + 1) / windows)
            result.update(
                _bounded_gap_matches(
                    source,
                    timing,
                    local_source_start,
                    local_source_end,
                    local_timing_start,
                    local_timing_end,
                )
            )
        return result
    matcher = difflib.SequenceMatcher(
        None,
        source[source_start:source_end],
        timing[timing_start:timing_end],
        autojunk=False,
    )
    result: set[tuple[int, int]] = set()
    for block in matcher.get_matching_blocks():
        for offset in range(block.size):
            result.add(
                (
                    source_start + block.a + offset,
                    timing_start + block.b + offset,
                )
            )
    return result
