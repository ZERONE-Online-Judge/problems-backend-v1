"""Prepare a reviewable source index from public citations and an intake manifest."""
import argparse
import collections
import hashlib
import html
import json
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit

from problems_service.source_catalog import edition
from tools.catalog_sources import kattis_source


# Published problem tables at https://koi.or.kr/koi/{year}/{round}/ .
# In 2021 the table links to the three separate booklets (second session).
KOI = {
    (2020, '2'): {'줄임말': '고1', '수 고르기': '초1', '버블버블': '중3'},
    (2021, '1'): {'지우개': '초1'},
    (2022, '1'): {'빵': '초1', '피하자': '중1 고1', 'ABBC': '고2'},
    (2022, '2'): {'제자리': '초1', '카드 바꾸기': '초2 중1', '레벨 업': '중4 고3'},
    (2023, '1'): {'크림빵': '초1', '블록 쌓기': '고3'},
    (2023, '2'): {'스케이트 연습': '초2 중1 고1', '지그재그': '중4 고2'},
    (2024, '1'): {'등교': '초1', '두 배': '초2 중1', '반품 회수': '초3 고1', '오름차순': '고3'},
    (2024, '2'): {'가로등': '초2 중1 고1'},
    (2025, '1'): {'먼 카드': '초1'},
    (2026, '1'): {'이웃': '초1'},
}
# Alternate publications checked against the statements, authors and samples.
# An online judge number alone is not evidence of the original contest or date.
UVA = {'coke': 10626, 'dominant': 10745, 'organising': 10766, 'princeandprincess': 10635,
       'saxophone': 10415, 'winningstreak': 11176, 'blocks': 10743, 'grass': 10382,
       'powersigns': 11166, 'councilling': 10511, 'sms': 11171}


def evidence(slug):
    result = []
    if slug in UVA:
        number = UVA[slug]
        result.append(['archive', 'UVa', str(number),
                       f'https://onlinejudge.org/external/{number // 100}/{number}.pdf'])
    if slug == 'organising':
        result.append(['reuse', 'Hungary 2013', '',
                       'https://icpc-contest-archive.github.io/contests/problemset/hungary-2013.html'])
    if slug == 'grass':
        result.append(['reuse', 'HKUST 2008', 'G',
                       'https://icpc-contest-archive.github.io/contests/problemset/hkust-2008.html'])
    # Third-party attributions are leads for a reviewer only.
    if slug in ('lottery', 'zipfsong'):
        link = {'lottery': 'alonsovidales/1951650', 'zipfsong': 'marsam/5846880'}[slug]
        result.append(['candidate', 'Spotify', slug, 'https://gist.github.com/' + link])
    return result


def stage_name(raw):
    if re.fullmatch(r'round_[a-z0-9]+', raw):
        return 'Round ' + raw[6:].upper()
    if raw == 'code_jam_to_io_for_women':
        return ''
    return raw.rsplit('/', 1)[-1].replace('_', ' ').title().replace('Emea', 'EMEA').replace('Apac', 'APAC')


def event_type(stage):
    value = stage.lower()
    if 'practice' in value or 'warmup' in value:
        return 'practice'
    if re.search('qualif|kval|prelim', value):
        return 'qualifier'
    if 'semifinal' in value:
        return 'semifinal'
    if 'final' in value:
        return 'final'
    return ''


def origin_links(record):
    return {x['url']: x['label'] for x in record.get('origin_links', [])
            if x['url'].startswith('https://open.kattis.com/problem-sources/')}


def section_data(row, record, url, ccc, plu):
    path = unquote(urlsplit(url).path)
    source = record.get('source')
    title = row['title']
    code = record.get('problem_code', '')
    if source == 'kattis':
        links = origin_links(record)
        if len(links) != 1:
            return []
        link, name = next(iter(links.items()))
        stage = division = ''
        if name == 'The 14th Zhejiang Provincial Collegiate Programming Contest' and path.endswith('/yetanothergameofstones'):
            return [dict(reference_url='https://sua.ac/wiki/2017-provincial-zhejiang/contest-en.pdf', code='G')]
        if name.startswith("Rujia Liu's Present 3:"):
            return [dict(reference_url='https://onlinejudge.org/contests/278-f2e8ebbf/problemset.pdf')]
        if name.startswith('Google Code Jam '):
            stage = re.sub(r'\b(?:19|20)\d{2}\b', '', name.removeprefix('Google Code Jam ')).strip()
            if stage.startswith('Practice'):
                stage = 'Practice'
        elif match := re.search(r'\b(Practice Session|Practice|Warmup|Day [0-9]|Qualifi(?:er|cation Round)|'
                                r'Finals?|Preliminar(?:y|ies)|Module [0-9A-Z]|(?:del|kval)tävling [0-9])\b', name, re.I):
            stage = match[1].title()
        if match := re.search(r'\b(?:(?:Div\.?|Division|Class)\s+[0-9A-Z]|Beginner|Advanced|Novice)\b', name):
            division = match[0]
        return [dict(reference_url=link, stage=stage, division=division, event_type=event_type(stage))]
    if source == 'library_checker' and '/library-checker-problems/' in path:
        return [dict(division=path.split('/')[-3], event_type='library', code=path.split('/')[-2])]
    if source == 'google':
        stage = stage_name(record.get('round') or record.get('year', ''))
        if stage.isdigit():
            return []
        return [dict(stage=stage, event_type=event_type(stage))]
    if source == 'google_special' and 'qualification_round' in path:
        return [dict(stage='Qualification Round', event_type='optimization', reference_url=url)]
    if source == 'cemc':
        result = []
        seen = set()
        for item in [record, *ccc[record['year'], record['title']]]:
            ident = item['problem_code']
            if re.fullmatch('[JS][0-9]+', ident) and ident not in seen:
                seen.add(ident)
                result.append(dict(division='Junior' if ident.startswith('J') else 'Senior',
                                   code=ident, reference_url=item['source_url']))
        return result
    if match := re.fullmatch(r'https://koi.or.kr/koi/(\d{4})/([12])/', url):
        year, stage = int(match[1]), match[2]
        codes = KOI.get((year, stage), {}).get(title, '').split()
        return [dict(stage=stage + '차', division=c[0] + '등부', code=c[1:], reference_url=url)
                for c in codes] or [dict(stage=stage + '차', reference_url=url)]
    if url.startswith('https://www.cs.plu.edu/~blahakd/HSProgrammingContest/'):
        kind = re.search('Novice|Advanced|Practice', path)
        if kind:
            practice = kind[0] == 'Practice'
            return [dict(division='' if practice else kind[0], event_type='practice' if practice else '',
                         reference_url=url.split('#')[0], code=plu.get(url, ''))]
    if source == 'gny':
        match = re.match(r'^([A-Z])\s*-', record['title'])
        return [dict(code=match[1] if match else '', reference_url=url)]
    if source == 'ucpc':
        match = re.search(r'/(qualifier|final)/', path)
        stage = match[1] if match else ''
        return [dict(stage=stage.title(), event_type=stage, code=code, reference_url=url)]
    if '/icpc-sinchon/SUAPC-Archive/' in path:
        prelim = 'Preliminary' in path
        if prelim and '/2026S/' in path:
            code = {'저울': 'A', 'SUAP-C': 'C'}.get(title, code)
        return [dict(stage='Preliminary Call' if prelim else '', event_type='practice' if prelim else '',
                     season='Summer' if '/2026S/' in path or 'Summer' in path else '', code=code, reference_url=url)]
    if source == 'chipcie' or url.startswith('https://chipcie.wisv.ch/archive/'):
        if path == '/archive/2020/dapc/problemset.pdf' and title == '잼 포장':
            code = 'J'
        return [dict(code=code, reference_url=url)]
    if match := re.search(r'· (?:ZOAC|HEPC) \d{4} (?:([A-Z]+) )?([A-Z]) ·', row['sources'].get('ko', '')):
        result = [dict(division=match[1] or '', code=match[2])]
        if extra := re.search(r'· Open ([A-Z]) ·', row['sources']['ko']):
            result.append(dict(division='Open', code=extra[1]))
        return result
    return []


def icpc_codes(page):
    # Exact problem URL and name. A problem reused by two regions can have two letters.
    codes = collections.defaultdict(dict)
    for line in page.splitlines():
        match = re.search(r'href="../contest/([a-z0-9-]+)\.html".*?<b>([A-Z])</b> '
                          r'<a href="../problem/[^"]+">([^<]+)</a>.*?title="(https://open.kattis.com/problems/[a-z0-9]+)"',
                          line)
        if match:
            slug, code, title, url = match.groups()
            codes[url, html.unescape(title)][slug] = code
    return codes


REGIONS = {
    'UKIEPC': 'ukiepc', 'ICPC Pacific Northwest': 'pacnw', 'ICPC NAQ': 'naq', 'NCPC': 'nordic',
    'North America East Division Contest': 'east-na', 'RMRC': 'rmc', 'ICPC NCNA Regionals': 'ncna',
    'Southeast USA Regionals Division 1': 'seusa', 'North Central Regional Contest': 'ncna',
    'ICPC North America Mid-Central Regional': 'mcpc', 'Mid-Central Regional Contest': 'mcpc',
}


def make_plan(rows, inventory, tasks, plu_docs, archive=None):
    by_url = collections.defaultdict(list)
    ccc = collections.defaultdict(list)
    for item in inventory.values():
        by_url[item.get('source_url')].append(item)
        if item['source'] == 'cemc' and item.get('problem_code'):
            ccc[item['year'], item['title']].append(item)
    plu = {}
    for key, item in plu_docs.items():
        if item.get('pages'):
            url = item['source'] + '#page=' + str(item['pages'][0])
            plu[url] = str(int(key[-2:])) if url not in plu else ''
    proposals = collections.defaultdict(set)
    plan = []
    records = {}
    for row in rows:
        text = row['sources'].get('en') or row['sources'].get('ko') or ''
        match = re.search(r'\]\((https?://[^)]+)', text)
        url = match[1] if match else ''
        record = inventory.get(tasks.get(row['source_id']))
        if record and record.get('source_url') != url:
            raise ValueError(f"Stale manifest for {row['id']}")
        if not record:
            record = by_url[url][0] if url and len(by_url[url]) == 1 else {}
        entry = dict(id=row['id'], key=key_for(row), sections=[], evidence=[])
        label = row['label']
        if label and not row['contest_id']:
            entry['sections'] = section_data(row, record, url, ccc, plu)
        if record.get('source') == 'kattis':
            records[row['id']] = url, record['title']
            entry['evidence'] = evidence(url.rsplit('/', 1)[-1])
            if label and (alias := kattis_source(record)):
                proposals[label].add(alias)
            value = str(record.get('source_difficulty', ''))
            if re.fullmatch(r'\d+(?:\.\d+)?(?: - \d+(?:\.\d+)?)?', value):
                low, *high = map(float, value.split(' - '))
                entry['rating'] = ['Kattis', low, high[0] if high else low]
        plan.append(entry)
    aliases = {}
    for label, choices in proposals.items():
        if len(choices) == 1:
            alias = next(iter(choices))
            if edition(alias)[1:] == edition(label)[1:] and alias != label:
                aliases[label] = alias
    # Verified in the corresponding contest booklets and Google's farewell announcement.
    for row in rows:
        label = row['label'] or ''
        if label == 'Google Farewell Rounds':
            aliases[label] = '2023 Coding Competitions Farewell Rounds'
        if label.startswith("Rujia Liu's Present 3:"):
            aliases[label] = "2011 Rujia Liu's Present 3"
        if label == 'The 14th Zhejiang Provincial Collegiate Programming Contest':
            aliases[label] = '2017 Zhejiang Provincial Collegiate Programming Contest'
    for entry, row in zip(plan, rows, strict=True):
        label = row['label']
        if not label or not entry['sections']:
            continue
        name = aliases.get(label, label)
        section = entry['sections'][0]
        if label == 'ICPC NCNA Regionals 2025 2026':
            name = '2025-2026 ICPC NCNA Regionals'
            # https://icpc-contest-archive.github.io/contests/contest/ncna-2025.html
            codes = {'Baby Shark': 'B', 'Jack and Jill': 'E', 'Jumping Spiders': 'F', 'Merging Items': 'G',
                     'Palindromic Paths': 'H', 'Shredded Bowling': 'J', 'Zip Line Course': 'K'}
            title = records.get(row['id'], (None, None))[1]
            if title in codes:
                section['code'] = codes[title]
        if ', adapted from ' in label:
            name = label.split(', adapted from ')[0].replace('Nordic Collegiate Programming Contest (NCPC)', 'NCPC')
        series, year, _ = edition(name)
        if archive and series in REGIONS and year:
            key = f'{REGIONS[series]}-{year}'
            code = archive.get(records.get(row['id']), {}).get(key)
            if code:
                section['code'] = code
        if season := re.search(r'\b(Spring|Summer|Fall|Winter|Autumn)\b', name, re.I):
            section['season'] = season[1].title()
            if series in ('Spring UT Invitational Contest', 'Fall UT Invitational Contest'):
                name = name.replace(season[0] + ' ', '')
        if re.match(r'^(Swedish PO |Programmeringsolympiadens )', label) and year:
            section['stage'] = re.sub(r'^(Swedish PO |Programmeringsolympiadens )', '', series).strip().title()
            section['event_type'] = event_type(section['stage'])
            name = f'{year} Swedish PO'
        if year:
            for prefix, family in [
                ('Baltic Olympiad in Informatics', 'BOI'), ('E-402-STFO ', 'E-402-STFO'),
                ('Doris ', 'Doris'), ('EGOI ', 'EGOI'), ('CodeSprint LA ', 'CodeSprint LA'),
                ('CodeSprintLA ', 'CodeSprint LA'),
            ]:
                if label.startswith(prefix):
                    name = f'{year} {family}'
            if series in ('ICPC Greater New York Regional Contest', 'Hong Kong Regional Contest Practice Session',
                          'Southeast USA Regionals Division 1'):
                name = f"{year} {series.removesuffix(' Regional Contest').removesuffix(' Practice Session').removesuffix(' Division 1')}"
            if series == 'ICPC Mid-Atlantic Regional Practice Contest':
                name = f'{year} ICPC Mid-Atlantic Regional Contest'
        if name != label:
            aliases[label] = name
    return dict(entries=plan, aliases=aliases)


def key_for(row):
    return hashlib.sha256(json.dumps([row[k] for k in ('id', 'source_id', 'title', 'label', 'url', 'contest_id', 'sources')],
                                     sort_keys=True).encode()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ('publications', 'inventory', 'tasks', 'plu'):
        parser.add_argument(arg, type=Path)
    parser.add_argument('--icpc', type=Path, help='Local snapshot of the ICPC archive judge/kattis.html')
    args = parser.parse_args()
    archive = icpc_codes(args.icpc.read_text(encoding='utf8')) if args.icpc else {}
    with args.inventory.open(encoding='utf8') as data:
        inventory = {item['id']: item for item in map(json.loads, data)}
    with args.tasks.open(encoding='utf8') as data:
        tasks = {item['problem_id']: item['id'] for item in map(json.loads, data)}
    print(json.dumps(make_plan(json.loads(args.publications.read_bytes()), inventory, tasks,
                               json.loads(args.plu.read_bytes()), archive), ensure_ascii=False, sort_keys=True))


if __name__ == '__main__':
    main()
