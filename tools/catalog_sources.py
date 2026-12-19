"""Build public source labels from an intake inventory and an Editor release manifest.

Run locally with inventory.jsonl and tasks.jsonl. Install the output as
catalog-sources.json in the Problems data directory by atomic rename. The keys
are Editor project IDs, not titles, author handles or public problem numbers.
"""

import argparse
import json
import re
from pathlib import Path


GOOGLE = {
    "codejam": "Google Code Jam", "kickstart": "Google Kick Start",
    "codejam_to_io": "Code Jam to I/O for Women", "farewell": "Google Farewell Rounds",
}
EVENTS = {"cemc": "CCC", "gny": "ICPC Greater New York", "koi": "KOI", "ucpc": "UCPC", "suapc": "SUAPC"}


def kattis_source(record):
    sources = {link["label"].strip() for link in record.get("origin_links", [])
               if "/problem-sources/" in link["url"] and link["label"].strip()}
    if len(sources) != 1:
        return None
    name = sources.pop()
    # Prefer the contest's own short name, keeping the edition year.
    acronym = re.search(r"\(([A-Z]{2,10})\)", name)
    year = re.search(r"\b(?:19|20)\d{2}\b", name)
    if acronym:
        return f"{year[0]} {acronym[1]}" if year else acronym[1]
    if year and "ICPC" in name:
        if "North Central North America and Southern California" in name:
            return name.split()[0] + " ICPC NCNA / SoCal"
        for phrase, short in (
            ("North America Regional", "ICPC NA Regional"),
            ("North America Championship", "ICPC NAC"),
            ("South Central, South East and Mid Atlantic", "ICPC SC / SE / Mid-Atlantic"),
            ("North American Qualifier", "ICPC NAQ"),
            ("North America Qualifier", "ICPC NAQ"),
            ("Pacific Northwest Regional", "ICPC Pacific Northwest"),
        ):
            if phrase in name:
                return f"{year[0]} {short}"
    if year and name.startswith("Google Code Jam "):
        return f"{year[0]} Google Code Jam"
    if year:
        for phrase, short in (
            ("Forritunarkeppni Framhaldsskólanna", "FF"),
            ("Atlantic Canadian Programming Competition", "Atlantic Canadian PC"),
            ("Atlantic Canadian Preliminary Contest", "Atlantic Canadian Prelim"),
            ("Alberta Collegiate Programming Contest", "Alberta CPC"),
            ("Calgary Collegiate Programming Contest", "Calgary CPC"),
            ("Virginia Tech High School Programming Contest", "Virginia Tech HS Contest"),
            ("CS@Mines High School Programming Competition", "CS@Mines HS Contest"),
            ("Rocky Mountain Regional Programming Contest", "RMRC"),
            ("University of Alberta Programming Contest", "UAlberta Programming Contest"),
            ("Mount Allison Programming Showdown", "MAPS"),
        ):
            if phrase in name:
                return f"{year[0]} {short}"
    name = name.removesuffix(" course")
    if len(name) > 30:
        name = re.sub(r" Programming (Contest|Competition)\b", " Contest", name)
    return name


def label(key, record):
    source = record.get("source", key.split("-")[0])
    if source == "kattis":
        return kattis_source(record)
    if source == "library_checker":
        return "Library Checker"
    # A few normalized PDF problems have a new suffix but retain the event ID.
    if source == "chipcie":
        match = re.fullmatch(r"chipcie-(\d{4})-([a-z]+)-.+", key)
        return f"{match[1]} {match[2].upper()}" if match else None
    if source == "google":
        event = GOOGLE.get(record.get("family"))
    else:
        event = EVENTS.get(source)
    if not event:
        return None
    year = record.get("year")
    if not year and source in {"koi", "suapc"}:
        match = re.match(r"(?:koi|suapc)-(\d{4})[sw]?-", key)
        year = match[1] if match else None
    return f"{year} {event}" if re.fullmatch(r"\d{4}", str(year)) else event


def build(inventory_path, tasks_path):
    with tasks_path.open(encoding="utf-8") as stream:
        tasks = {}
        for task in map(json.loads, stream):
            project = task["problem_id"]
            if not re.fullmatch("[0-9a-f]{32}", project) or project in tasks:
                raise ValueError("Invalid or duplicate Editor project ID")
            tasks[project] = task["id"]
    wanted = set(tasks.values())
    with inventory_path.open(encoding="utf-8") as stream:
        records = {r["id"]: r for r in map(json.loads, stream) if r["id"] in wanted}
    return {project: name for project, key in tasks.items() if (name := label(key, records.get(key, {})))}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inventory", type=Path)
    parser.add_argument("tasks", type=Path)
    args = parser.parse_args()
    print(json.dumps(build(args.inventory, args.tasks), ensure_ascii=False, sort_keys=True))
