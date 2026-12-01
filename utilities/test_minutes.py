import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

from html_to_minutes import DEFAULT_TEMPLATE, build_minutes, extract_speakers
from minutes_to_html import build_html_fragment, identify_source, parse_webvtt_file


HERE = Path(__file__).resolve().parent
MEETING_DATE = date(2026, 11, 27)


class MinutesWebVTTTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)

    def write(self, name, text):
        path = self.directory / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_example_produces_minutes_and_attendees(self):
        path = HERE / "input" / "ATAGCGmeeting'stranscript_11272026.txt"
        self.assertEqual(identify_source(path), "transcript")
        fragment = build_html_fragment([path], MEETING_DATE)
        self.assertIn("Miriam Fukushima: </cite><span class=\"text\">Am I still sharing my screen.", fragment)
        self.assertIn("Rémi Bétin", extract_speakers(fragment))
        document = build_minutes(fragment, DEFAULT_TEMPLATE.read_text(encoding="utf-8"), MEETING_DATE, "Miriam Fukushima")
        self.assertIn("27 November 2026", document)
        self.assertIn(fragment.splitlines()[0], document)
        self.assertIn("Rémi Bétin", document)

    def test_webvtt_cues_with_chat_align_across_midnight(self):
        transcript = self.write(
            "captions.txt",
            "\ufeffWEBVTT\n\nNOTE comment\nignored\n\ncue-1\n00:01.250 --> 00:02.500 align:start\n"
            "Alice: First &amp; <b>second</b>\nline\n\n"
            "00:03.000 --> 00:04.000\n<v Bob>Hi &lt;there&gt;</v>\n",
        )
        chat = self.write(
            "chat.txt", "2026-11-28 00:00:00 From Charlie to Everyone:\n  Chat\n"
        )
        with self.assertRaisesRegex(ValueError, "recording-start"):
            build_html_fragment([transcript, chat], MEETING_DATE)
        fragment = build_html_fragment(
            [transcript, chat], MEETING_DATE, datetime(2026, 11, 27, 23, 59, 58)
        )
        self.assertLess(fragment.index("Alice"), fragment.index("Charlie"))
        self.assertLess(fragment.index("Charlie"), fragment.index("Bob"))
        self.assertIn("First &amp; second line", fragment)
        self.assertIn("Hi &lt;there&gt;", fragment)
        self.assertIn('<p class="chat">', fragment)
        messages = parse_webvtt_file(transcript, datetime(2026, 11, 27, 23, 59, 58))
        self.assertEqual(messages[0].timestamp, datetime(2026, 11, 27, 23, 59, 59, 250000))

    def test_bad_webvtt_cues_report_errors(self):
        for cue, error in [
            ("00:01.000 --> 00:02.000\nNo speaker", "no speaker label"),
            ("00:02.000 --> 00:01.000\nAlice: text", "end must be after"),
            ("00:60.000 --> 01:01.000\nAlice: text", "invalid WebVTT cue timing"),
            ("00:01.000 --> 00:02.000\n<v Alice>Hi</v><v Bob>Hello</v>", "multiple voice labels"),
        ]:
            with self.subTest(cue=cue):
                path = self.write("bad.vtt", "WEBVTT\n\n" + cue + "\n")
                with self.assertRaisesRegex(ValueError, error):
                    build_html_fragment([path], MEETING_DATE)

    def test_duplicate_transcripts_are_rejected(self):
        vtt = self.write("a.vtt", "WEBVTT\n\n00:01.000 --> 00:02.000\nAlice: text\n")
        captions = self.write("captions.txt", "[Alice] 09:00:00\nText\n")
        with self.assertRaisesRegex(ValueError, "Only one transcript"):
            build_html_fragment([vtt, captions], MEETING_DATE)

    def test_existing_closed_captions_and_chat(self):
        captions = self.write("captions.txt", "[Alice] 09:00:00\nHello um there.\n\n[Alice] 09:00:02\nAgain.\n")
        chat = self.write("chat.txt", "2026-11-27 09:00:01 From Bob to Everyone:\n  Hi\n")
        fragment = build_html_fragment([captions, chat], MEETING_DATE)
        self.assertLess(fragment.index("Hello there."), fragment.index("Bob"))
        self.assertLess(fragment.index("Bob"), fragment.index("Again."))
        self.assertEqual(len(extract_speakers(fragment)), 2)

    def test_guided_run_with_webvtt_and_chat(self):
        vtt = self.write("a.vtt", "WEBVTT\n\n00:01.000 --> 00:02.000\nAlice: Hello\n")
        chat = self.write("chat.txt", "2026-11-27 09:00:02 From Bob to Everyone:\n  Hi\n")
        answers = "\n".join([
            str(vtt), str(chat), "2026-11-27", "2026-11-27T09:00:00",
            "", "", "Alice", "", str(self.directory), "", "",
        ])
        result = subprocess.run(
            [sys.executable, str(HERE / "make_minutes.py")],
            input=answers, text=True, capture_output=True, check=True,
        )
        self.assertIn("Recording start", result.stdout)
        output = (self.directory / "minutes_Nov27_2026.html").read_text(encoding="utf-8")
        self.assertLess(output.index("Alice: </cite>"), output.index("Bob: </cite>"))
        self.assertIn("<dd> Bob </dd>", " ".join(output.split()))

    def test_command_line_pipeline(self):
        vtt = self.write(
            "a.vtt",
            "WEBVTT\n\n00:01.000 --> 00:02.000\nAlice: Hello\n\n"
            "00:02.000 --> 00:03.000\nAlice: Again\n",
        )
        fragment = self.directory / "fragment.html"
        subprocess.run(
            [sys.executable, str(HERE / "minutes_to_html.py"), str(vtt),
             "--meeting-date", "2026-11-27", "-o", str(fragment)],
            check=True, capture_output=True, text=True,
        )
        self.assertIn("Hello<br>Again", fragment.read_text(encoding="utf-8"))
        output = self.directory / "minutes.html"
        subprocess.run(
            [sys.executable, str(HERE / "html_to_minutes.py"), str(fragment),
             "--meeting-date", "2026-11-27", "--chair", "Chair", "--output", str(output)],
            check=True, capture_output=True, text=True,
        )
        self.assertIn("Alice", output.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
