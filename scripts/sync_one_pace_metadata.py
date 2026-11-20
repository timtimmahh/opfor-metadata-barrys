#!/usr/bin/env python3
"""Bring this repo up to date with a local clone of ladyisatis/one-pace-metadata.

Existing NFOs stay in place, so entry IDs, folders and artwork stay stable:

- A release of an episode we already have becomes a filename alias of its NFO.
- An episode we don't have gets a new NFO, using the same fields as
  OnePaceOrganizer's process_nfo().
- A re-cut (same episode number, no chapters in common, and no current release
  left of the old cut) takes over the episode: it gets a new NFO, because the
  old title and plot describe different content, and the old cut's filenames
  become archived aliases of it, so opfor offers the re-cut as a re-release.
  The old cut's NFO and thumbnail are removed; libraries that still have the old
  video keep their local copy.

NFOs created here are marked "generated" in index_overrides.json and rewritten on
every run, so they pick up descriptions published after the release. Barry's NFOs
are never modified, only removed when a re-cut replaces them.

Aliases are merged into index_overrides.json, and each filename's release status
(current or archived in one-pace-metadata) is written to releases.json. Then
metadata-index.json is rebuilt by build_metadata_index.py. Running this again with
the same input changes nothing.
"""

import argparse
import json
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path

import yaml

from build_metadata_index import ROOT, build_index, slug, without_brackets


VIDEO_SUFFIX = re.compile(r"\.(?:mkv|mp4)$", re.I)
RESOLUTION = re.compile(r"\[(\d{3,4})p\]", re.I)
SPECIALS_ARC = 0
CONTENT_RATING = "TV-14"


def stem_of(name: str) -> str:
    return VIDEO_SUFFIX.sub("", name)


def chapter_ranges(text) -> list[tuple[int, int]]:
    ranges = []
    for part in str(text or "").split(","):
        match = re.fullmatch(r"\s*(\d+)(?:\s*-\s*(\d+))?\s*", part)
        if not match:
            return []
        ranges.append((int(match[1]), int(match[2] or match[1])))
    return ranges


def chapters_overlap(a, b) -> bool:
    """Unknown chapters on either side count as overlapping."""
    if not a or not b:
        return True
    return any(s1 <= e2 and s2 <= e1 for s1, e1 in a for s2, e2 in b)


def load_releases(source: Path) -> list[dict]:
    """Current releases, best first, followed by archived ones.

    A release in episodes/archive is archived even when data.json still lists it:
    the source sometimes archives a superseded release without removing it from
    the active episodes. Its data.json fields are kept, as they are the fuller ones.
    """
    data = json.loads((source / "metadata/data.json").read_text(encoding="utf-8"))
    archived = []
    for path in sorted((source / "episodes/archive").glob("*.yml")):
        info = yaml.safe_load(path.read_text(encoding="utf-8"))
        crc = str((info.get("hashes") or {}).get("crc32") or path.stem).upper()
        archived.append(dict(info, crc=crc, archived=True))
    archived_crcs = {release["crc"] for release in archived}
    current = []
    for crc, info in data["episodes"].items():
        if crc.upper() in archived_crcs:
            archived = [r if r["crc"] != crc.upper() else dict(info, crc=r["crc"], archived=True) for r in archived]
        else:
            current.append(dict(info, crc=crc, archived=False))
    current.sort(key=lambda r: (str(r.get("released", "")), resolution(r), r["crc"]), reverse=True)
    return current + archived


def resolution(release: dict) -> int:
    match = RESOLUTION.search(file_name(release))
    return int(match[1]) if match else 0


def file_name(release: dict) -> str:
    return (release.get("file") or {}).get("name") or ""


def episode_nfo(release: dict, description: dict, season: int, episode: int) -> bytes:
    chapters = str(release.get("manga_chapters") or "").strip()
    anime = str(release.get("anime_episodes") or "").strip()
    title = description.get("title") or without_brackets(stem_of(file_name(release)))
    if release.get("extended"):
        title += " (Extended)"
    if chapter_ranges(chapters):
        title = f"[{chapters}] {title}"
        original = f"Chapters {chapters}, Episodes {anime}" if anime else f"Chapters {chapters}"
    else:
        original = description.get("originaltitle") or ""
    released = str(release.get("released") or "")
    date = re.split(r"[T ]", released)[0]

    root = ET.Element("episodedetails")

    def add(tag, value):
        if value not in ("", None):
            ET.SubElement(root, tag).text = str(value)

    add("plot", description.get("description"))
    add("customrating", CONTENT_RATING)
    add("dateadded", released)
    add("title", title)
    add("originaltitle", original)
    add("year", date.split("-")[0])
    add("sorttitle", episode)
    add("mpaa", CONTENT_RATING)
    # one-pace-metadata stores seconds; Jellyfin's <runtime> is in minutes.
    duration = release.get("duration")
    if isinstance(duration, int) and duration > 0:
        add("runtime", round(duration / 60))
    add("showtitle", "One Piece")
    add("episode", episode)
    add("season", season)
    add("premiered", date)
    add("aired", date)
    ET.indent(root)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"


class Sync:
    def __init__(self, library: Path, overrides: dict, source: Path, current_stems: set[str]):
        self.library = library
        self.current_stems = current_stems
        self.overrides = overrides
        data = json.loads((source / "metadata/data.json").read_text(encoding="utf-8"))
        self.descriptions = {(d["arc"], d["episode"]): d for d in data["descriptions"]["en"]}
        index = build_index(library, overrides)
        self.entries = index["entries"]
        self.by_filename = dict(index["by_filename"])
        self.by_hash = dict(index["by_hash"])
        self.arcs = {arc["season_number"]: (arc_id, arc) for arc_id, arc in index["arcs"].items()}
        self.specials_id, self.specials = next(
            (arc_id, arc) for arc_id, arc in index["arcs"].items() if arc["kind"] == "special")
        self.by_key = {}
        for entry_id, entry in self.entries.items():
            if entry["variant"] in ("standard", "extended"):
                self.by_key[(entry["episode_id"], entry["variant"] == "extended")] = entry_id
        self.new_files: dict[Path, bytes] = {}
        self.removed_files: list[Path] = []
        self.releases: dict[str, dict] = {}
        self.report = defaultdict(list)

    def episode_id(self, release: dict) -> str:
        if release["arc"] == SPECIALS_ARC:
            name = re.sub(r"\s+(?:Extended|Alternate\b.*)$", "",
                          without_brackets(stem_of(file_name(release))), flags=re.I)
            return f"onepace:{self.specials_id}:{slug(name)}"
        arc_id = self.arcs[release["arc"]][0]
        return f"onepace:{arc_id}:{release['episode']:03d}"

    def alias(self, stem: str, crc: str, entry_id: str):
        path = self.entries[entry_id]["nfo_path"]
        override = self.overrides.setdefault(path, {})
        override["aliases"] = sorted({*override.get("aliases", []), stem})
        self.by_filename[stem] = entry_id
        self.by_hash.setdefault(crc, entry_id)

    def arc_for(self, arc_number: int) -> dict:
        return self.specials if arc_number == SPECIALS_ARC else self.arcs[arc_number][1]

    def render(self, release: dict, stem: str, relative: str, episode: int):
        arc = self.arc_for(release["arc"])
        description = self.descriptions.get((release["arc"], release["episode"]), {})
        if not description.get("description"):
            self.report["generated NFO without a description yet"].append(stem)
        data = episode_nfo(release, description, arc["season_number"], episode)
        target = self.library / relative
        if not target.exists() or target.read_bytes() != data:
            self.new_files[target] = data

    def refresh(self, release: dict, stem: str):
        """Rewrite an NFO this script generated earlier from current source data."""
        entry = self.entries[self.by_filename[stem]]
        if self.overrides.get(entry["nfo_path"], {}).get("generated") and \
                entry["nfo_path"] == f"{entry['nfo_path'].rsplit('/', 1)[0]}/{stem}.nfo":
            self.render(release, stem, entry["nfo_path"], entry["episode_number"])

    def generate(self, release: dict, stem: str, episode_id: str) -> str:
        arc_number = release["arc"]
        arc = self.arc_for(arc_number)
        if arc_number == SPECIALS_ARC:
            used = (e["episode_number"] for e in self.entries.values() if e["kind"] == "special")
            episode = max(used, default=0) + 1
        else:
            episode = release["episode"]
        relative = f"{arc['folder']}/{stem}.nfo"
        if (self.library / relative).exists():
            raise ValueError(f"{relative} exists but is not in the index")
        self.render(release, stem, relative, episode)
        variant = "extended" if release.get("extended") else "standard"
        # Explicit, because names like "Loguetown 01 - Extended Cut" defeat the
        # builder's filename parsing and would collide with the standard entry.
        self.overrides[relative] = {"episode_id": episode_id, "variant": variant, "generated": True}
        entry_id = f"{episode_id}:{variant}"
        ranges = [list(r) for r in chapter_ranges(release.get("manga_chapters"))]
        self.entries[entry_id] = {
            "episode_id": episode_id, "variant": variant, "nfo_path": relative,
            "kind": "special" if arc_number == SPECIALS_ARC else "episode",
            "episode_number": episode, "chapters": {"ranges": ranges},
        }
        self.by_key[(episode_id, variant == "extended")] = entry_id
        self.by_filename[stem] = entry_id
        self.by_hash[release["crc"]] = entry_id
        return entry_id

    def filenames(self, entry_id: str) -> list[str]:
        path = self.entries[entry_id]["nfo_path"]
        return [stem_of(path.rsplit("/", 1)[-1].removesuffix(".nfo")),
                *self.overrides.get(path, {}).get("aliases", [])]

    def replace_cut(self, old_id: str, new_id: str):
        """Hand the old cut's episode over to the re-cut at new_id.

        The re-cut's NFO keeps its path; it takes the episode ID, the old cut's
        filenames become its aliases, and the old cut's NFO and thumbnails go.
        """
        old_path = self.entries[old_id]["nfo_path"]
        new_path = self.entries[new_id]["nfo_path"]
        old_names = self.filenames(old_id)
        self.overrides.pop(old_path, None)
        override = self.overrides[new_path]
        override["episode_id"] = self.entries[old_id]["episode_id"]
        override["aliases"] = sorted({*override.get("aliases", []), *old_names})
        base = self.library / old_path.removesuffix(".nfo")
        for path in (self.library / old_path, Path(f"{base}-thumb.png"), Path(f"{base}-thumb.jpg")):
            if path.exists():
                self.removed_files.append(path)
        entry = self.entries.pop(new_id)
        entry["episode_id"] = override["episode_id"]
        self.entries[old_id] = entry
        self.by_key[(entry["episode_id"], entry["variant"] == "extended")] = old_id
        for name in old_names + [n for n, i in self.by_filename.items() if i == new_id]:
            self.by_filename[name] = old_id
        self.report["re-cut replaces the old cut"].append(
            f"{new_path.split('/')[-1]} (replaces {old_path.split('/')[-1]})")

    def migrate_recut(self, stem: str):
        """Fold a re-cut generated as its own episode (ID "<episode>-<crc>") into the episode."""
        entry_id = self.by_filename[stem]
        entry = self.entries[entry_id]
        match = re.fullmatch(r"(.+)-[0-9a-f]{8}", entry["episode_id"])
        if not match or not self.overrides.get(entry["nfo_path"], {}).get("generated"):
            return
        old_id = self.by_key.get((match[1], entry["variant"] == "extended"))
        if old_id and not self.current_stems & set(self.filenames(old_id)):
            self.replace_cut(old_id, entry_id)

    def apply(self, release: dict):
        name, crc = file_name(release), release["crc"]
        if not name:
            self.report["skipped: no filename in source"].append(crc)
            return
        stem = stem_of(name)
        status = "archived" if release["archived"] else "current"
        if self.releases.get(stem, {}).get("status") != "current":
            self.releases[stem] = {"status": status, "released": str(release.get("released") or ""), "crc32": crc}
        if stem in self.by_filename:
            if not release["archived"]:
                self.migrate_recut(stem)
                self.refresh(release, stem)
            return
        if crc in self.by_hash:
            self.alias(stem, crc, self.by_hash[crc])
            self.report["alias: same CRC, different filename"].append(stem)
            return

        arc_number = release["arc"]
        if arc_number != SPECIALS_ARC and arc_number not in self.arcs:
            raise ValueError(
                f"{stem}: arc {arc_number} has no folder here; add the arc folder, "
                "season.nfo and tvshow.nfo <namedseason> first")
        episode_id = self.episode_id(release)
        extended = bool(release.get("extended"))
        target = self.by_key.get((episode_id, extended))
        ranges = chapter_ranges(release.get("manga_chapters"))

        if target is None:
            if release["archived"]:
                self.report["skipped: archived release of an unknown episode"].append(stem)
                return
            self.generate(release, stem, episode_id)
            self.report["new NFO: episode not in this repo"].append(stem)
        elif chapters_overlap(ranges, [tuple(r) for r in self.entries[target]["chapters"]["ranges"]]):
            self.alias(stem, crc, target)
            label = "archived" if release["archived"] else "current"
            self.report[f"alias: {label} re-release"].append(stem)
        elif release["archived"]:
            self.report["skipped: archived release numbered differently"].append(
                f"{stem} (vs {self.entries[target]['nfo_path'].split('/')[-1]})")
        else:
            recut_id = f"{episode_id}-{crc.lower()}"
            new_id = self.generate(release, stem, recut_id)
            if self.current_stems & set(self.filenames(target)):
                # The old cut is still a current release: keep both episodes.
                self.report["new NFO: re-cut next to a current cut"].append(
                    f"{stem} (vs {self.entries[target]['nfo_path'].split('/')[-1]})")
            else:
                self.replace_cut(target, new_id)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", type=Path, required=True, help="Clone of one-pace-metadata")
    parser.add_argument("--library", type=Path, default=ROOT / "One Pace")
    parser.add_argument("--overrides", type=Path, default=ROOT / "scripts" / "index_overrides.json")
    parser.add_argument("--releases", type=Path, default=ROOT / "scripts" / "releases.json")
    parser.add_argument("--dry-run", action="store_true", help="Report without writing files")
    args = parser.parse_args()
    try:
        status = json.loads((args.source / "metadata/status.json").read_text(encoding="utf-8"))
        overrides = json.loads(args.overrides.read_text(encoding="utf-8"))
        releases = load_releases(args.source)
        current_stems = {stem_of(file_name(r)) for r in releases if not r["archived"] and file_name(r)}
        sync = Sync(args.library.resolve(), overrides, args.source, current_stems)
        for release in releases:
            sync.apply(release)
    except (OSError, ValueError, KeyError, yaml.YAMLError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1

    print(f"one-pace-metadata version {status['version']} ({status['last_update']})")
    for label, items in sorted(sync.report.items()):
        print(f"\n{label}: {len(items)}")
        for item in sorted(items):
            print(f"  {item}")
    if args.dry_run:
        print("\nDry run: nothing written.")
        return 0

    for path, data in sync.new_files.items():
        path.write_bytes(data)
    for path in sync.removed_files:
        path.unlink()
    args.overrides.write_text(
        json.dumps(overrides, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    args.releases.write_text(
        json.dumps(sync.releases, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return subprocess.call([
        sys.executable, str(Path(__file__).with_name("build_metadata_index.py")),
        "--library", str(args.library), "--overrides", str(args.overrides),
        "--releases", str(args.releases)])


if __name__ == "__main__":
    sys.exit(main())
