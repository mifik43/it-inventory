"""Conservative organization reconciliation using only KKM location metadata.

No network calls, no secret fields in the preview or signed selection tokens.
"""
import hashlib
import json
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass

FORMS = {'ип', 'ооо', 'ао', 'пао', 'зао', 'оао', 'нко', 'муп', 'гуп'}
EXPANDED = {
    'индивидуальный предприниматель': 'ип',
    'общество с ограниченной ответственностью': 'ооо',
    'публичное акционерное общество': 'пао',
    'акционерное общество': 'ао',
}
EMPTY = {'', '-', '—', 'не указан', 'не указано', 'нет данных'}


def clean(value):
    if not isinstance(value, str):
        return ''
    s = unicodedata.normalize('NFKC', value).casefold().replace('ё', 'е')
    s = re.sub(r'[«»“”\"\']', '', s)
    s = re.sub(r'\s+', ' ', s).strip(' ,;')
    return '' if s in EMPTY else s


def city_key(value):
    return re.sub(r'^(?:г\.\s*|г\s+|город\s+)', '', clean(value))


def entity_key(value):
    s = clean(value)
    for phrase, form in EXPANDED.items():
        if s.startswith(phrase + ' '):
            s = form + s[len(phrase):]
            break
    parts = s.split(' ', 1)
    return (parts[0], parts[1]) if len(parts) == 2 and parts[0] in FORMS else ('', s)


def entity_index(organizations):
    result = defaultdict(set)
    for org in organizations:
        names = {entity_key(org.name), entity_key(org.full_name)}
        explicit_forms = {form for form, name in names if form and name}
        inferred = explicit_forms or ({clean(org.type)} & FORMS)
        for form, name in names:
            if not name:
                continue
            result[('', name)].add(org.id)
            if form:
                result[(form, name)].add(org.id)
            else:
                for candidate_form in inferred:
                    result[(candidate_form, name)].add(org.id)
    return result


def location_key(value):
    # Keep house numbers, punctuation and qualifiers: do not infer approximate
    # address/brand matches or confuse different outlets in the same city.
    return clean(value)


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':')).encode()).hexdigest()


@dataclass(frozen=True)
class Suggestion:
    org_id: int | None
    reason: str
    strong: bool = False
    fingerprint: str = ''
    evidence: tuple = ()


class Matcher:
    def __init__(self, objects, organizations):
        self.entities = entity_index(organizations)
        self.cities = defaultdict(list)
        for obj in objects:
            city = city_key(obj.get('city'))
            if city:
                key = entity_key(obj.get('legal_entity'))
                matches = self.entities.get(key, set()) if key[1] else set()
                self.cities[city].append({
                    'id': obj['id'], 'name': location_key(obj.get('name')),
                    'address': location_key(obj.get('address')), 'entity': (obj.get('legal_entity') or '')[:500] if isinstance(obj.get('legal_entity'), str) else '',
                    'orgs': sorted(matches),
                })
        for rows in self.cities.values():
            rows.sort(key=lambda item: item['id'])

    def suggest(self, provider):
        city = city_key(provider.city)
        rows = self.cities.get(city, [])
        if not rows:
            return Suggestion(None, 'Город отсутствует в реестре ККМ')
        names = {location_key(provider.site), location_key(provider.object_location)} - {''}
        address = location_key(provider.address)
        site_hits = [r for r in rows if r['name'] and r['name'] in names]
        address_hits = [r for r in rows if address and address == r['address']]
        entity = entity_key(provider.legal_entity_site)
        entity_orgs = self.entities.get(entity, set()) if entity[1] else set()
        # Distinct site/address evidence pointing to different records cannot
        # silently override one another even if this would suggest a target.
        if site_hits and address_hits:
            shared = {r['id'] for r in site_hits} & {r['id'] for r in address_hits}
            if not shared:
                return Suggestion(None, 'Объект и адрес указывают на разные записи ККМ')
            selected = [r for r in rows if r['id'] in shared]
            reason = 'Город, объект и адрес'
        elif site_hits or address_hits:
            selected = site_hits or address_hits
            reason = 'Город и объект' if site_hits else 'Город и адрес'
        else:
            # City-wide fallback is a suggestion for manual selection only.
            # Do not silently use a subset of the city if another KKM object
            # doesn't have a uniquely identified organization.
            selected = rows
            reason = 'Город (без точного совпадения объекта)'
            if len(entity_orgs) == 1:
                entity_hits = [r for r in rows if set(r['orgs']) == entity_orgs]
                if entity_hits:
                    selected = entity_hits
                    reason = 'Город и Юр. лицо площадки (без точного объекта)'
        strong = bool(site_hits or address_hits)
        targets = {org_id for r in selected for org_id in r['orgs']}
        evidence = tuple(sorted({r['entity'] or 'Юр. лицо не указано' for r in selected}))
        if any(len(r['orgs']) != 1 for r in selected):
            return Suggestion(None, 'Юр. лицо ККМ отсутствует или не найдено однозначно', evidence=evidence)
        if len(targets) != 1:
            return Suggestion(None, 'В городе или объекте несколько организаций', evidence=evidence)
        target = next(iter(targets))
        if entity_orgs and target not in entity_orgs:
            return Suggestion(None, 'Юр. лицо площадки провайдера противоречит ККМ', evidence=evidence)
        if len(entity_orgs) > 1:
            return Suggestion(None, 'Юр. лицо площадки провайдера неоднозначно', evidence=evidence)
        # Relocation and all city-only suggestions need human selection; never
        # choose automatically for a different assigned organization.
        fingerprint = digest([provider.id, provider.organization_id, city, sorted(names), address,
                              entity, sorted(entity_orgs), rows, target, reason])
        return Suggestion(target, reason, strong, fingerprint, evidence)
