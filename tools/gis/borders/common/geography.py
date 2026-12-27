"""Regional navigation over immutable release keys. Keep keys and owner editions intact."""
import json
import os
import re
import tempfile
from pathlib import Path

# Specific shared features precede the political entities which refer to them.
AREAS = {
    'transregional/caspian-sea': 'caspian',
    'transregional/black-sea': 'black-sea|azov',
    'transregional/caucasus': 'caucasus|artsakh|karabakh|armenia|azerbaijan|nakhchivan|zangezur|kars',
    'asia/central-asia': 'aral|bukhara|khiva|turkestan|central-asia|kazakhstan',
    'europe/eastern-europe': 'dniester|dniestr|ukraine|belarus|russia|rus|crimea|minsk|mozyr|berezina|bessarabia|eastern-front|niemen',
    'transregional/soviet-union': 'soviet|ussr|rsfsr',
    'europe/northern-europe': 'baltic|latvia|lithuania|estonia|vilnius|riga|zarasai|finland|sweden|denmark|norway|scandinavia|fin',
    'europe/central-europe': 'central-europe|german[a-z]*|austria[a-z]*|hungar[a-z]*|bohemia|czech[a-z]*|poland|polish|warsaw|lublin|prussia|przemsza|memel|teschen|burgenland|swissboundaries3d|swiss|switzerland|silesia|general-government|deu[0-9]*|berlin-division',
    'europe/balkans': 'balkan[a-z]*|romania|serbia|albania|greece|rumelia|montenegro|grc|mne|kardzhali|tamrash|san-stefano|bulgaria',
    'europe/italy': 'italy|italian|vatican',
    'europe/iberia': 'iberia|spain|esp|portugal',
    'europe/western-europe': 'netherlands|france|belgium|monaco|britain|ireland',
    'asia/east-asia': 'hong-kong|macau|korea[a-z]*|kor|roc|china|chinese|japan|jpn|mongolia|abagaitu|manchuria|taiwan|ryukyu',
    'asia/south-asia': 'siachen|india|pakistan|nepal|bhutan|tibet|kashmir',
    'asia/southeast-asia': 'indonesia|vietnam|thailand|burma|myanmar|malaysia',
    'asia/west-asia': 'iran|irn|arabia|ionia|turkey|yemen|oman|aden|anatolia',
    'transregional/ottoman-empire': 'ottoman',
    'north-america/northern-america': 'canada|united-states|north-america|alaska',
    'north-america/mexico': 'mexico',
    'south-america/andes': 'chile|peru|bolivia',
    'south-america/southern-cone': 'argentina|uruguay|paraguay',
    'south-america/brazil': 'brazil',
    'south-america/amazon': 'amazon',
    'africa/north-africa': 'egypt|libya|morocco|algeria|tunisia',
    'oceania/australasia': 'australia|new-zealand',
    'polar/arctic': 'arctic|greenland',
    'polar/antarctica': 'antarctica',
}
MATCHERS = [(area, re.compile(r'(?:^|[-_/])(?:'+terms+r')(?=$|[-_/.])')) for area,terms in AREAS.items()]


def region(path):
    text = path.lower()
    if 'reviewed-boundaries-2026-10-22/' in text:
        return 'europe/italy'
    if 'saint-helena' in text:
        return 'africa/shared'
    if 'coastline-catalogs' in text:
        return 'global/reference-maps'
    if text.startswith('reports/history/'):
        return 'global/history'
    if text.startswith('reports/map-analysis/'):
        return 'global/map-analysis'
    if text.startswith('reports/development/'):
        return 'global/technical'
    if 'caspian-aral-shorelines/aral-' in text:
        return 'asia/central-asia'
    if 'sardinia-lankaran' in text or 'khiva-bukovina' in text:
        return 'transregional/shared'
    if 'ussr-1922-caspian' in text:
        return 'transregional/caspian-sea'
    for area, pattern in MATCHERS:
        if pattern.search(text):
            return area
    for name in ('africa','europe','asia','north-america','south-america','oceania'):
        if re.search(r'(?:^|[-_/])'+name+r'(?=$|[-_/.])',text):
            return name+'/shared'
    if text.startswith('reports/hydro/'):
        return 'global/hydrography'
    if text.startswith('reports/places/'):
        return 'global/places'
    if 'lsib' in text or 'natural-earth' in text:
        return 'global/reference-maps'
    if text.startswith('reports/borders/validation/'):
        return 'global/boundary-evidence'
    if text.startswith('reports/borders/history/'):
        return 'global/history'
    if text.startswith('reports/borders/'):
        return 'global/boundaries'
    return 'global/unclassified'


def checked(root, key):
    if not re.fullmatch(r'[a-z0-9-]+/[a-z0-9-]+',key):
        raise ValueError('Invalid regional directory')
    out = Path(root)
    for part in ['geography', *key.split('/')]:
        out = out / part
        if out.is_symlink() or out.is_junction():
            raise ValueError('Linked geography directory')
    return out


def regional_path(key):
    parts=key.split('/')
    if any(not part or part.startswith('.') or ':' in part or chr(92) in part for part in parts):
        raise ValueError('Unsafe regional path')
    if key.startswith('reports/places/'):
        return 'global/places/records/'+'/'.join(parts[2:])
    if key.startswith('tools/historical-library/sources/'):
        return region(key)+'/sources/'+'/'.join(parts[3:])
    if not key.startswith('reports/') or len(parts)<3:
        raise ValueError('Expected a report or historical source')
    if len(parts)<5:
        return region(key)+'/'+'/'.join(parts[1:])
    topic=re.sub(r'-2026-?\d{2}-?\d{2}$','',parts[3])
    return region(key)+'/'+topic+'/'+'/'.join(parts[4:])


def write_catalog(root, revision, files):
    if not re.fullmatch('[0-9a-f]{40}',revision):
        raise ValueError('Missing edition identity')
    groups = {}
    occupied=set()
    for path,entry in sorted(files.items()):
        if not path.startswith(('reports/', 'tools/historical-library/sources/')):
            continue
        if path.endswith('/.gitignore'):
            continue
        if any(part in ('','.','..') or part.startswith('.') for part in path.split('/')) or '\\' in path:
            raise ValueError('Invalid source key')
        location=regional_path(path)
        if location.casefold() in occupied:
            raise ValueError('Regional path collision: '+location)
        occupied.add(location.casefold())
        groups.setdefault(region(path),{})[path] = dict(sha256=entry['sha256'],bytes=entry['bytes'],location=location)
    for area,items in groups.items():
        folder = checked(root,area)
        folder.mkdir(parents=True,exist_ok=True)
        dest = folder/'index.json'
        if dest.is_symlink() or (dest.exists() and json.loads(dest.read_bytes()).get('schema')!='pando-region-v1'):
            raise ValueError('Non-catalog file at '+str(dest))
        data = json.dumps(dict(schema='pando-region-v1',revision=revision,files=items),ensure_ascii=False,indent=1).encode()+b'\n'
        if dest.exists() and dest.read_bytes()==data:
            continue
        with tempfile.NamedTemporaryFile(dir=folder,delete=False) as tmp:
            name=Path(tmp.name)
            try:
                tmp.write(data)
                tmp.close()
                os.replace(name,dest)
            finally:
                name.unlink(missing_ok=True)
    return {area:len(items) for area,items in groups.items()}
