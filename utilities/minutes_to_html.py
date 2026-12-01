#!/usr/bin/env python3

from __future__ import annotations

import argparse
import html
import re
from dataclasses import dataclass
from datetime import datetime, date, time, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Iterable


CHAT_LINE_RE = re.compile(r"^(?P<timestamp>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) From (?P<speaker>.+?) to Everyone:$")
CC_LINE_RE = re.compile(r"^\[(?P<speaker>.+?)\] (?P<timestamp>\d{2}:\d{2}:\d{2})$")
DATE_IN_FILENAME_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
FILLER_RE = re.compile(r"(?:\b(?:um|uh)\b(?!-)(?:[,.]+)?|\.\.\.|\u2026)", re.IGNORECASE)
VTT_HEADER_RE = re.compile(r"^WEBVTT(?:[ \t].*)?$")
VTT_TIMESTAMP = r"(?:(?:\d{2,}):)?[0-5]\d:[0-5]\d\.\d{3}"
VTT_TIMING_RE = re.compile(
    rf"^(?P<start>{VTT_TIMESTAMP})[ \t]+-->[ \t]+(?P<end>{VTT_TIMESTAMP})(?:[ \t]+.*)?$"
)
VTT_VOICE_RE = re.compile(r"^<v(?:\.[^ >]+)*\s+([^>]+)>(.*)$", re.DOTALL)
VTT_SPEAKER_RE = re.compile(r"^([^:\n]+):\s*(.*)$", re.DOTALL)


@dataclass(frozen=True)
class Message:
    timestamp: datetime
    speaker: str
    text: str
    sort_key: tuple[datetime, int]
    source_order: int
    source: str = "transcript"  # "chat" or "transcript"


@dataclass
class PendingMessage:
    timestamp: datetime
    speaker: str
    lines: list[str]
    source_order: int


def normalize_speaker(name: str) -> str:
    name = re.sub(r'^Replying to\s+".*":\s*$', "", name).strip()
    name = re.sub(r"\s+", " ", name)
    return name.casefold()


def parse_chat_file(path: Path) -> list[Message]:
    lines = path.read_text(encoding="utf-8").splitlines()
    messages: list[Message] = []
    current: PendingMessage | None = None
    source_order = 0

    for line in lines:
        match = CHAT_LINE_RE.match(line)
        if match:
            if current is not None:
                messages.append(
                    Message(
                        timestamp=current.timestamp,
                        speaker=current.speaker,
                        text="\n".join(current.lines).strip(),
                        sort_key=(current.timestamp, current.source_order),
                        source_order=current.source_order,
                        source="chat",
                    )
                )
            timestamp = datetime.strptime(match.group("timestamp"), "%Y-%m-%d %H:%M:%S")
            current = PendingMessage(
                timestamp=timestamp,
                speaker=match.group("speaker").strip(),
                lines=[],
                source_order=source_order,
            )
            source_order += 1
            continue

        if current is None:
            continue

        stripped = line.strip()
        if not stripped:
            if current.lines and current.lines[-1] != "":
                current.lines.append("")
            continue

        current.lines.append(stripped)

    if current is not None:
        messages.append(
            Message(
                timestamp=current.timestamp,
                speaker=current.speaker,
                text="\n".join(current.lines).strip(),
                sort_key=(current.timestamp, current.source_order),
                source_order=current.source_order,
                source="chat",
            )
        )

    return messages


def parse_closed_caption_file(path: Path, meeting_date: date) -> list[Message]:
    lines = path.read_text(encoding="utf-8").splitlines()
    messages: list[Message] = []
    current_speaker: str | None = None
    current_timestamp: datetime | None = None
    current_lines: list[str] = []
    source_order = 0

    def flush() -> None:
        nonlocal current_speaker, current_timestamp, current_lines, source_order
        if current_speaker is None or current_timestamp is None or not current_lines:
            return
        messages.append(
            Message(
                timestamp=current_timestamp,
                speaker=current_speaker,
                text=" ".join(line.strip() for line in current_lines if line.strip()).strip(),
                sort_key=(current_timestamp, source_order),
                source_order=source_order,
            )
        )
        source_order += 1
        current_speaker = None
        current_timestamp = None
        current_lines = []

    for line in lines:
        if not line.strip():
            flush()
            continue

        match = CC_LINE_RE.match(line)
        if match:
            flush()
            current_speaker = match.group("speaker").strip()
            time_only = datetime.strptime(match.group("timestamp"), "%H:%M:%S").time()
            current_timestamp = datetime.combine(meeting_date, time_only)
            continue

        if current_speaker is not None:
            current_lines.append(line.strip())

    flush()
    return messages


def is_webvtt(path: Path) -> bool:
    with path.open(encoding="utf-8-sig") as file:
        return bool(VTT_HEADER_RE.fullmatch(file.readline().rstrip("\r\n")))


def vtt_offset(timestamp: str) -> timedelta:
    parts = timestamp.split(":")
    seconds, milliseconds = parts[-1].split(".")
    return timedelta(
        hours=int(parts[0]) if len(parts) == 3 else 0,
        minutes=int(parts[-2]),
        seconds=int(seconds),
        milliseconds=int(milliseconds),
    )


class CueTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def parse_webvtt_file(path: Path, recording_start: datetime) -> list[Message]:
    text = path.read_text(encoding="utf-8-sig")
    blocks = re.split(r"\n[ \t]*\n", text.replace("\r\n", "\n").replace("\r", "\n").strip())
    header = blocks[0].splitlines()
    if not header or not VTT_HEADER_RE.fullmatch(header[0]):
        raise ValueError(f"{path}: invalid WebVTT header.")

    messages: list[Message] = []
    for block in blocks[1:]:
        lines = block.splitlines()
        if not lines:
            continue
        if lines[0] in ("STYLE", "REGION", "NOTE") or lines[0].startswith(("NOTE ", "NOTE\t")):
            continue
        timing_index = 0 if "-->" in lines[0] else 1
        if timing_index >= len(lines) or not (timing := VTT_TIMING_RE.fullmatch(lines[timing_index])):
            raise ValueError(f"{path}: invalid WebVTT cue timing in {lines[0]!r}.")
        start = vtt_offset(timing.group("start"))
        if vtt_offset(timing.group("end")) <= start:
            raise ValueError(f"{path}: WebVTT cue end must be after its start.")
        payload = " ".join(line.strip() for line in lines[timing_index + 1:])
        speaker_match = VTT_VOICE_RE.match(payload) or VTT_SPEAKER_RE.match(payload)
        if not speaker_match or not speaker_match.group(1).strip():
            raise ValueError(f"{path}: WebVTT cue at {timing.group('start')} has no speaker label.")
        if re.search(r"<v(?:\.[^ >]+)*\s+", speaker_match.group(2)):
            raise ValueError(f"{path}: WebVTT cue at {timing.group('start')} has multiple voice labels.")
        speaker = html.unescape(speaker_match.group(1).strip())
        parser = CueTextParser()
        parser.feed(speaker_match.group(2))
        parser.close()
        timestamp = recording_start + start
        source_order = len(messages)
        messages.append(
            Message(
                timestamp=timestamp,
                speaker=speaker,
                text="".join(parser.parts).strip(),
                sort_key=(timestamp, source_order),
                source_order=source_order,
            )
        )
    return messages


def identify_source(path: Path) -> str:
    if is_webvtt(path):
        return "transcript"
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if not line.strip():
            continue
        if CHAT_LINE_RE.match(line):
            return "chat"
        if CC_LINE_RE.match(line):
            return "transcript"
        break
    filename = path.name.casefold()
    if "chat" in filename:
        return "chat"
    if "caption" in filename or "transcript" in filename:
        return "transcript"
    raise ValueError(f"Could not identify {path} as a chat, closed caption, or WebVTT export.")


def date_from_filename(path: Path) -> date | None:
    match = DATE_IN_FILENAME_RE.search(path.name)
    return date.fromisoformat(match.group()) if match else None


def parse_recording_start(value: str) -> datetime:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?", value):
        raise ValueError("Recording start must be a local date and time (YYYY-MM-DDTHH:MM:SS).")
    return datetime.fromisoformat(value)


def merge_messages(messages: Iterable[Message]) -> list[Message]:
    ordered = sorted(messages, key=lambda message: message.sort_key)
    merged: list[Message] = []

    for message in ordered:
        if merged and normalize_speaker(merged[-1].speaker) == normalize_speaker(message.speaker) and merged[-1].source == message.source:
            previous = merged[-1]
            combined_text = previous.text + ("\n" if previous.text and message.text else "") + message.text
            merged[-1] = Message(
                timestamp=previous.timestamp,
                speaker=previous.speaker,
                text=combined_text,
                sort_key=previous.sort_key,
                source_order=previous.source_order,
                source=previous.source,
            )
            continue

        merged.append(message)

    return merged


def clean_text(text: str) -> str:
    cleaned = FILLER_RE.sub("", text)
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r" *\n *", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    cleaned = re.sub(r"\s+([,.;:!?])", r"\1", cleaned)
    return cleaned.strip()


def render_html(messages: Iterable[Message]) -> str:
    blocks = []
    for message in messages:
        speaker = html.escape(message.speaker)
        text = html.escape(clean_text(message.text)).replace("\n", "<br>")
        css_class = "chat" if message.source == "chat" else "message"
        blocks.append(
            f'<p class="{css_class}"><cite class="speaker">{speaker}: </cite>'
            f'<span class="text">{text}</span></p>'
        )
    return "\n".join(blocks)


def build_html_fragment(
    input_paths: Iterable[Path],
    meeting_date: date | None = None,
    recording_start: datetime | None = None,
) -> str:
    if recording_start is not None and recording_start.utcoffset() is not None:
        raise ValueError("Recording start must be a local date and time without a timezone.")
    chat_path: Path | None = None
    transcript_path: Path | None = None
    for path in input_paths:
        source = identify_source(path)
        if source == "chat":
            if chat_path is not None:
                raise ValueError("Only one chat export can be processed at a time.")
            chat_path = path
        else:
            if transcript_path is not None:
                raise ValueError("Only one transcript can be processed at a time.")
            transcript_path = path

    chat_messages = parse_chat_file(chat_path) if chat_path else []
    if meeting_date is None and chat_messages:
        meeting_date = chat_messages[0].timestamp.date()
    if meeting_date is None and transcript_path:
        meeting_date = date_from_filename(transcript_path)
        if meeting_date is None and recording_start is not None:
            meeting_date = recording_start.date()
    if transcript_path and meeting_date is None:
        raise ValueError(
            "A transcript without chat data needs --meeting-date, --recording-start, "
            "or a YYYY-MM-DD date in its filename."
        )

    transcript_messages: list[Message] = []
    if transcript_path and meeting_date is not None:
        if is_webvtt(transcript_path):
            if chat_path and recording_start is None:
                raise ValueError("Combining WebVTT with chat requires --recording-start.")
            start = recording_start or datetime.combine(meeting_date, time.min)
            transcript_messages = parse_webvtt_file(transcript_path, start)
        else:
            transcript_messages = parse_closed_caption_file(transcript_path, meeting_date)
    merged = merge_messages(chat_messages + transcript_messages)
    return render_html(merged)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Merge a transcript and chat export into HTML.")
    parser.add_argument(
        "input_files",
        type=Path,
        nargs="+",
        help="One chat export, one closed caption or WebVTT transcript, or both in either order",
    )
    parser.add_argument(
        "--recording-start",
        type=parse_recording_start,
        help="Local recording start date and time (YYYY-MM-DDTHH:MM:SS); required for WebVTT with chat",
    )
    parser.add_argument(
        "--meeting-date",
        type=date.fromisoformat,
        help="Meeting date (YYYY-MM-DD); inferred from chat, the transcript filename, or --recording-start",
    )
    parser.add_argument("-o", "--output", type=Path, required=True, help="Path to write the HTML fragment")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    html_fragment = build_html_fragment(args.input_files, args.meeting_date, args.recording_start)
    args.output.write_text(html_fragment + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()