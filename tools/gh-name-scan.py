#!/usr/bin/env python3
"""
GitHub name scanner: find free user/organization names by prefix.

Generates every valid name "<prefix><N chars>" and checks, in random
order, whether "https://github.com/<name>" exists. A 404 means "no account or
organization with this name" (a candidate), 200/3xx means the name is
taken. Results are appended to a CSV log (like RealiTLScanner does):
names already in the log with a final status (FREE/TAKEN) are skipped
on the next run, names that ended with ERROR are checked again.

Note: 404 does not guarantee that the name can be registered.
Suspended, flagged and reserved names also return 404. The final check
is the "Create organization" form itself.

Examples:
	python gh-name-scan.py --length 1
	python gh-name-scan.py --length 0-2 --delay 10-30
	python gh-name-scan.py --prefix gesu --length 2 --charset abc-
	python gh-name-scan.py --config other.ini
	GITHUB_TOKEN=ghp_xxx python gh-name-scan.py --api --length 2

CSV (";"-separated) columns: CHECKED_AT;HTTP_CODE;NAME
(status is derived from HTTP_CODE; empty code = network error)

Exit codes:
	0 - success (also after Ctrl+C or a stop on repeated errors)
	2 - invalid input (bad option or config, missing token for --api)

Config: gh-name-scan.ini next to this script (or --config PATH), section
[scan]; every key there is required. Create it from the tracked template:
copy gh-name-scan.example.ini to gh-name-scan.ini (the copy is ignored by
git). CLI flags override config values.
"""

import argparse
import configparser
import csv
import itertools
import os
import random
import re
import signal
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

# Settings come from an INI file (section [scan]); CLI flags override them.
DEFAULT_CONFIG = os.path.join(
	os.path.dirname(os.path.abspath(__file__)), "gh-name-scan.ini"
)
CONFIG_SECTION = "scan"

# key -> converter applied to the raw INI text.
SETTING_TYPES = {
	"prefix": str,
	"length": str,
	"charset": str,
	"out": str,
	"delay": str,
	"timeout": float,
	"retries": int,
	"max_errors": int,
	"web_url": str,
	"api_url": str,
}

CSV_DELIMITER = ";"
CSV_HEADER = ["CHECKED_AT", "HTTP_CODE", "NAME"]
FINAL_STATUSES = {"FREE", "TAKEN"}
MAX_NAME_LEN = 39
USER_AGENT = "gh-name-scan/1.0 (+https://github.com/Gesugao-san/scripts)"

# GitHub login rules: letters, digits, single hyphens, no edge hyphens.
NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$", re.IGNORECASE)

# HTTP code -> status; anything not listed is handled by classify().
STATUS_BY_CODE = {
	200: "TAKEN",
	301: "TAKEN",
	302: "TAKEN",
	404: "FREE",
}

_stop = False


def log(message: str) -> None:
	"""Print a progress/diagnostic message to stderr."""
	print(message, file=sys.stderr)


def _on_sigint(_sig, _frame) -> None:
	"""Finish the current request and stop cleanly on Ctrl+C."""
	global _stop
	if _stop:
		sys.exit(130)
	_stop = True
	log("\n[!] Stopping after the current name (Ctrl+C again to abort)...")


def _parse_range(value: str, number: str, kind: str, cast):
	"""
	Parse "X" or "MIN-MAX" into a (low, high) pair.

	:param value: text to parse.
	:param number: regex for one number.
	:param kind: name used in error messages ("length", "delay").
	:param cast: int or float.
	:raises argparse.ArgumentTypeError: on a malformed spec.
	"""
	match = re.fullmatch(rf"\s*({number})\s*(?:-\s*({number})\s*)?", str(value))
	if not match:
		raise argparse.ArgumentTypeError(
			f"bad {kind}: {value!r} (use X or MIN-MAX)"
		)
	low = cast(match.group(1))
	high = cast(match.group(2) or low)
	if low > high:
		raise argparse.ArgumentTypeError(f"bad {kind}: {value!r} (MIN > MAX)")
	return low, high


def parse_length(value: str) -> range:
	"""Parse a suffix length spec ("N" or "MIN-MAX") into a range."""
	low, high = _parse_range(value, r"\d+", "length", int)
	return range(low, high + 1)


def parse_delay(value: str) -> tuple:
	"""Parse a delay spec ("S" or random "MIN-MAX", seconds)."""
	return _parse_range(value, r"\d+(?:\.\d+)?", "delay", float)


def generate_names(prefix: str, lengths, charset: str):
	"""
	Yield valid GitHub names "prefix + suffix" for every suffix length.

	:param prefix: fixed name start.
	:param lengths: iterable of suffix lengths.
	:param charset: characters allowed in the suffix.
	"""
	seen = set()
	for length in lengths:
		for chars in itertools.product(charset, repeat=length):
			name = (prefix + "".join(chars)).lower()
			if name in seen:
				continue
			seen.add(name)
			if len(name) > MAX_NAME_LEN or not NAME_RE.match(name):
				continue
			yield name


def load_done(path: str) -> set:
	"""
	Read the CSV log and return names that already have a final status.

	The last row for a name wins, so a later ERROR re-opens the name and
	a later FREE/TAKEN closes it.

	:param path: CSV log path.
	:returns: set of lower-case names to skip.
	"""
	if not os.path.exists(path):
		return set()
	latest = {}
	with open(path, newline="", encoding="utf-8") as handle:
		for row in csv.DictReader(handle, delimiter=CSV_DELIMITER):
			name = (row.get("NAME") or "").strip().lower()
			if not name:
				continue
			latest[name] = code_status((row.get("HTTP_CODE") or "").strip())
	return {name for name, status in latest.items() if status in FINAL_STATUSES}


def open_log(path: str):
	"""
	Open the CSV log for appending, writing the header for a new file.

	:returns: (file handle, csv.writer).
	"""
	is_new = not os.path.exists(path) or os.path.getsize(path) == 0
	handle = open(path, "a", newline="", encoding="utf-8")
	writer = csv.writer(handle, delimiter=CSV_DELIMITER)
	if is_new:
		writer.writerow(CSV_HEADER)
		handle.flush()
	return handle, writer


def classify(code: int) -> str:
	"""Map an HTTP status code to FREE / TAKEN / ERROR."""
	if code in STATUS_BY_CODE:
		return STATUS_BY_CODE[code]
	if 300 <= code < 400:
		return "TAKEN"
	return "ERROR"


def code_status(text: str) -> str:
	"""Status for an HTTP code read from the log ("" or junk = ERROR)."""
	if not text.isdigit():
		return "ERROR"
	return classify(int(text))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
	"""Return 3xx as-is: a redirect already means the name is in use."""

	def redirect_request(self, *args, **kwargs):
		return None


def _to_seconds(value):
	"""Convert a Retry-After header to float seconds (None if absent/odd)."""
	if not value:
		return None
	try:
		return max(0.0, float(value))
	except ValueError:
		return None


def request_code(url: str, timeout: float, token):
	"""
	Send one HEAD request without following redirects.

	:returns: (HTTP code, Retry-After seconds or None).
	"""
	headers = {"User-Agent": USER_AGENT}
	if token:
		headers["Authorization"] = f"Bearer {token}"
		headers["Accept"] = "application/vnd.github+json"
	req = urllib.request.Request(url, method="HEAD", headers=headers)
	opener = urllib.request.build_opener(_NoRedirect)
	try:
		with opener.open(req, timeout=timeout) as resp:
			return resp.status, None
	except urllib.error.HTTPError as err:
		retry_after = err.headers.get("Retry-After") if err.headers else None
		return err.code, _to_seconds(retry_after)


def check_name(name: str, base_url: str, timeout: float, retries: int, token):
	"""
	Check one name, retrying on 429/403-rate-limit/5xx/network errors.

	:returns: (status, http_code); http_code is "" on a network failure.
	"""
	url = f"{base_url.rstrip('/')}/{name}"
	backoff = 5.0
	code = ""
	for attempt in range(1, retries + 1):
		try:
			code, retry_after = request_code(url, timeout, token)
		except (urllib.error.URLError, OSError) as err:
			log(f"    {name}: network error ({err}), try {attempt}/{retries}")
			code, retry_after = "", None
		else:
			status = classify(code)
			if status != "ERROR":
				return status, code
		if attempt == retries or _stop:
			break
		wait = retry_after if retry_after is not None else backoff
		log(f"    {name}: HTTP {code or '-'}, waiting {wait:.0f}s")
		time.sleep(wait)
		backoff = min(backoff * 2, 300.0)
	return "ERROR", code


def load_settings(path: str) -> dict:
	"""
	Read and type-convert the [scan] section of the INI config.

	:param path: config file path.
	:returns: settings dict keyed like SETTING_TYPES.
	:raises ValueError: on a missing file, section, key or a bad value.
	"""
	parser = configparser.ConfigParser(interpolation=None)
	if not parser.read(path, encoding="utf-8"):
		raise ValueError(
			f"config not found: {path} "
			"(copy gh-name-scan.example.ini to gh-name-scan.ini)"
		)
	if not parser.has_section(CONFIG_SECTION):
		raise ValueError(f"{path}: no [{CONFIG_SECTION}] section")
	section = parser[CONFIG_SECTION]
	missing = [key for key in SETTING_TYPES if key not in section]
	if missing:
		raise ValueError(f"{path}: missing keys: {', '.join(missing)}")
	settings = {}
	for key, convert in SETTING_TYPES.items():
		try:
			settings[key] = convert(section[key].strip())
		except ValueError:
			raise ValueError(f"{path}: bad {key}: {section[key]!r}") from None
	return settings


def config_path(argv) -> str:
	"""Pick --config out of argv before the full parser is built."""
	pre = argparse.ArgumentParser(add_help=False)
	pre.add_argument("--config", default=DEFAULT_CONFIG)
	return pre.parse_known_args(argv)[0].config


def build_parser(settings: dict) -> argparse.ArgumentParser:
	"""Build the CLI parser with defaults taken from the config."""
	parser = argparse.ArgumentParser(
		description="Find free GitHub user/org names: <prefix><N chars>.",
	)
	add = parser.add_argument
	add(
		"--config", default=DEFAULT_CONFIG,
		help="INI config path (default: gh-name-scan.ini next to the script)",
	)
	add(
		"-p", "--prefix", default=settings["prefix"],
		help="fixed name start (default: %(default)s)",
	)
	add(
		"-n", "--length", type=parse_length,
		default=parse_length(settings["length"]),
		help=f'suffix length: "N" or "MIN-MAX" '
		f'(default: {settings["length"]})',
	)
	add(
		"-c", "--charset", default=settings["charset"],
		help="suffix characters (default: a-z0-9-)",
	)
	add(
		"-o", "--out", default=settings["out"],
		help="CSV log path (default: %(default)s)",
	)
	add(
		"-d", "--delay", type=parse_delay,
		default=parse_delay(settings["delay"]),
		help=f'seconds between requests: "S" or random "MIN-MAX" '
		f'(default: {settings["delay"]})',
	)
	add(
		"-t", "--timeout", type=float, default=settings["timeout"],
		help="request timeout, s (default: %(default)s)",
	)
	add(
		"-r", "--retries", type=int, default=settings["retries"],
		help="attempts per name (default: %(default)s)",
	)
	add(
		"-e", "--max-errors", type=int, default=settings["max_errors"],
		help="stop after N errors in a row, 0 = never (default: %(default)s)",
	)
	add(
		"--api", action="store_true",
		help="use api.github.com/users/<name> with GITHUB_TOKEN "
		"(5000 req/h instead of scraping github.com)",
	)
	add("--base-url", help="override the URL names are appended to")
	add(
		"--dry-run", action="store_true",
		help="only list the names that would be checked",
	)
	return parser


def scan(todo: list, args, base_url: str, token) -> dict:
	"""
	Check every name in todo, appending one CSV row per name.

	:returns: counts per status.
	"""
	counts = {"FREE": 0, "TAKEN": 0, "ERROR": 0}
	streak = 0  # consecutive ERROR results
	handle, writer = open_log(args.out)
	try:
		for index, name in enumerate(todo, 1):
			if _stop:
				break
			status, code = check_name(
				name, base_url, args.timeout, args.retries, token
			)
			stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
			writer.writerow([stamp, code, name])
			handle.flush()  # every row survives a crash or Ctrl+C
			counts[status] += 1
			mark = "+" if status == "FREE" else " "
			print(f"[{mark}] {index}/{len(todo)} {name}: {status} ({code})")
			streak = streak + 1 if status == "ERROR" else 0
			if args.max_errors and streak >= args.max_errors:
				log(
					f"[!] {streak} errors in a row (rate limit or ban?), "
					"stopping. Rerun later: logged names are skipped."
				)
				break
			if index < len(todo):
				time.sleep(random.uniform(*args.delay))
	finally:
		handle.close()
	return counts


def main(argv=None) -> int:
	"""Entry point: generate, skip known, check, log."""
	try:
		settings = load_settings(config_path(argv))
		parser = build_parser(settings)
	except (ValueError, argparse.ArgumentTypeError, configparser.Error) as err:
		log(f"[x] {err}")
		return 2
	args = parser.parse_args(argv)
	if not args.charset:
		log("[x] --charset is empty")
		return 2

	token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
	if args.api and not token:
		log("[x] --api needs GITHUB_TOKEN (or GH_TOKEN) in the environment")
		return 2
	if not args.api:
		token = None  # never send the token to github.com HTML pages
	default_url = settings["api_url"] if args.api else settings["web_url"]
	base_url = args.base_url or default_url

	done = load_done(args.out)
	names = generate_names(args.prefix, args.length, args.charset)
	todo = [name for name in names if name not in done]
	random.shuffle(todo)  # random order: no alphabetical pattern in requests
	log(f"[i] {len(todo)} to check, {len(done)} already in {args.out}")

	if args.dry_run:
		print("\n".join(todo))
		return 0
	if not todo:
		return 0

	signal.signal(signal.SIGINT, _on_sigint)
	counts = scan(todo, args, base_url, token)
	log(
		f"[i] FREE {counts['FREE']}, TAKEN {counts['TAKEN']}, "
		f"ERROR {counts['ERROR']} -> {args.out}"
	)
	return 0


if __name__ == "__main__":
	sys.exit(main())
