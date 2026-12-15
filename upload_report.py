"""Thai Auto Upload reports. The queue digest only uses allowlisted labels and short IDs."""
from collections import Counter
import re

from auto_upload import MAX_PUBLICATION_RECONCILIATIONS
from upload_logging import THAI_TIME


FIELD_LABELS = {
    'DEDBIT': {'c3dub': 'ภาษาเสียง', 'c3sub': 'ภาษาคำบรรยาย', 'c35res': 'ความละเอียด',
               'c41type': 'ประเภทอัลบั้ม', 'c4genre': 'หมวดเพลง'},
    'BITSUSE': {'c100type': 'ประเภทเนื้อหา', 'c100type2': 'ประเภทย่อย', 'c100cat': 'ประเทศ/หมวด',
                'c182cat': 'ประเทศ/หมวด', 'c184cat': 'ประเทศ/หมวด', 'c184type': 'ประเภทภาพ'},
}
FIELD_GROUPS = {'missing_fields': 'ยังขาด', 'invalid_fields': 'ค่าไม่ถูกต้อง',
                'unknown_fields': 'ไม่พบช่องในฟอร์ม', 'missing_confirmations': 'รอยืนยัน'}
ISSUES = {
    'multiple_release_codes': 'พบหลายรหัสในงานเดียว',
    'origin_requires_review': 'ต้องตรวจที่มาของไฟล์',
    'destination_schema_unavailable': 'ยังอ่านฟอร์มปลายทางไม่ได้',
    'catalog_identity_ambiguous': 'ข้อมูลตรงกับหลายรายการ',
    'conflicting_evidence': 'หลักฐานขัดแย้งกัน',
    'censorship_claim_conflict': 'ข้อมูลการเซ็นเซอร์ขัดแย้งกัน',
    'existing_value_conflicts_with_evidence': 'ค่าในฟอร์มขัดกับหลักฐาน',
    'explicit_invalid_value': 'ค่าที่กำหนดเองใช้ไม่ได้',
}
STATE_LABELS = {
    'draft': 'รอข้อมูล', 'prepared': 'เตรียมแล้ว', 'published': 'รอตรวจ .torrent',
    'verified': 'ตรวจ .torrent ผ่าน', 'rechecking': 'ตรวจไฟล์บนโหนด', 'seeding': 'เริ่ม seed',
    'cancelled': 'ยกเลิก', 'publication_uncertain': 'ยังไม่ยืนยันผลส่ง', 'submitting': 'รอยืนยันผลส่ง',
    'verification_failed': 'ตรวจ .torrent ไม่ผ่าน', 'adding': 'รอยืนยันการเพิ่มงาน',
    'seed_uncertain': 'ยังไม่ยืนยันการเพิ่มงาน',
}


def publication_checks(job):
    attempts = (job.get('publication_check') or {}).get('attempts')
    return attempts if type(attempts) is int and attempts >= 0 else 0


def draft_details(job, *, codes=False):
    readiness = job.get('readiness') or {}
    labels = FIELD_LABELS.get(job.get('target_site'), {})
    details = []
    for key, label in FIELD_GROUPS.items():
        values = readiness.get(key) or []
        if not values:
            continue
        if codes:
            names = [f'{labels[v]} ({v})' if v in labels else str(v) for v in values]
        else:
            names = list(dict.fromkeys(labels[v] for v in values if v in labels))
            if len(names) < len(values):
                names.append('ช่องอื่นในฟอร์ม')
        details.append(label + ' ' + ', '.join(names))
    issues = readiness.get('category_issues') or (job.get('category_review') or {}).get('issues') or []
    if issues:
        reasons = []
        for issue in issues:
            key, _, field = issue.partition(':')
            reason = ISSUES.get(key, 'ตรวจข้อมูลต้นทาง')
            if field and codes:
                reason += f' ({field})'
            reasons.append(reason)
        details.append('หมวดหมู่ต้องตรวจสอบ · ' + ', '.join(dict.fromkeys(reasons)))
    return details


def _queue_group(job):
    state = job['state']
    if state in ('submitting', 'publication_uncertain'):
        attempts = publication_checks(job)
        if state == 'publication_uncertain' and not job.get('listing') and not job.get('target_hash'):
            progress = f'{attempts}/{MAX_PUBLICATION_RECONCILIATIONS}'
            if attempts < MAX_PUBLICATION_RECONCILIATIONS:
                return 'waiting', 'รอตรวจผลส่ง ' + progress + ' ครั้ง'
            return 'action', 'ยังยืนยันผลส่งไม่ได้ (' + progress + ') ตรวจรายการของฉันก่อนส่งซ้ำ'
        return 'action', 'ตรวจผลส่งที่เว็บก่อนส่งซ้ำ'
    if state in ('adding', 'seed_uncertain', 'verification_failed'):
        return 'action', STATE_LABELS[state]
    details = []
    if (job.get('publication_retry') or {}).get('manual_publish_required') is True:
        details.append('รอคำสั่ง publish')
    if state in ('draft', 'prepared'):
        duplicate = (job.get('duplicate_check') or {}).get('status')
        if duplicate == 'unknown' and state == 'prepared' and not details:
            return 'waiting', 'รอตรวจงานซ้ำอีกครั้ง'
        if duplicate in ('unknown', 'duplicate', 'possible_duplicate'):
            details.append('การตรวจงานซ้ำยังไม่ผ่าน')
        if state == 'draft':
            details.extend(draft_details(job))
            return 'draft', ' · '.join(details) or 'ตรวจข้อมูลฟอร์ม'
    if details:
        return 'action', ' · '.join(details)
    return 'waiting', STATE_LABELS.get(state, 'รอตรวจสถานะ')


def _queue_lines(jobs):
    groups = {'action': {}, 'draft': {}, 'waiting': {}}
    for job in jobs:
        section, reason = _queue_group(job)
        site = job.get('target_site')
        if site not in FIELD_LABELS:
            site = 'ปลายทาง'
        groups[section].setdefault((site, reason), []).append(job['id'])
    headings = {'action': '⚠️ ต้องตรวจสอบ', 'draft': '📝 Draft รอข้อมูลฟอร์ม', 'waiting': '⏳ อยู่ในคิว'}
    for section, group in groups.items():
        if not group:
            continue
        heading = f'\n<b>{headings[section]} {sum(map(len, group.values()))} งาน</b>\n'
        for (site, reason), ids in group.items():
            line = heading + f'• {site} ×{len(ids)} · {reason}'
            heading = ''
            short = [key[:12] for key in ids[:3] if re.fullmatch('[0-9a-f]{64}', key)]
            if short:
                line += '\n   ' + ', '.join(short)
                if len(ids) > 3:
                    line += f' และอีก {len(ids)-3} งาน'
            yield line, len(ids)


def summary_message(jobs, now, *, processed, discovered, skipped, status,
                    outcomes=(), limit=None, elapsed_seconds=None):
    result = {'completed': 'จบรอบ', 'failed': 'รอบขัดข้อง', 'stopped': 'หยุดก่อนจบรอบ',
              'browser_unavailable': 'เบราว์เซอร์ไม่พร้อม พักงานเว็บ'}.get(status, 'รอตรวจสถานะ')
    if elapsed_seconds is not None:
        minutes, seconds = divmod(max(0, round(elapsed_seconds)), 60)
        result += f' · {minutes} นาที {seconds:02d} วินาที' if minutes else f' · {seconds} วินาที'
    quota = f'{processed}/{limit}' if limit else str(processed)
    lines = ['<b>📋 Auto Upload · สรุปคิวงาน</b>',
             now.astimezone(THAI_TIME).strftime('%d/%m/%Y %H:%M น.') + ' · ' + result,
             f'ใช้โควตา {quota} งาน · พบใหม่ {discovered} งาน']
    counts = Counter('error' if item.get('error') and item['state'] != 'draft' else item['state']
                     for item in outcomes)
    if counts:
        labels = {**STATE_LABELS, 'error': 'ติดปัญหา'}
        lines.append('ผลรอบนี้  ' + ' · '.join(f'{label} {counts[state]}' for state, label in labels.items()
                                              if counts[state]))
    held = skipped.get('draft_unchanged', 0) + skipped.get('draft_retry_deferred', 0)
    if held:
        lines.append(f'พัก Draft ที่ข้อมูลเดิม {held} งานโดยไม่ใช้โควตา')
    for key, label in (('source_node_unavailable', 'โหนดต้นทางไม่พร้อม'),
                       ('source_torrent_missing', 'ไม่พบงานในโปรแกรมบิตต้นทาง'),
                       ('storage_recheck_busy', 'รอคิว recheck บนพื้นที่เดียวกัน'),
                       ('storage_recheck_unverified', 'ยังยืนยันสถานะ recheck ไม่ได้'),
                       ('storage_inventory_unverified', 'ยังยืนยันรายการบนโหนดไม่ได้'),
                       ('rule_disabled_or_changed', 'กฎปิดอยู่หรือเปลี่ยนไป'),
                       ('publish_disabled', 'ปิดการส่งงาน'), ('seed_disabled', 'ปิดการ seed')):
        if skipped.get(key):
            lines.append(f'• {label} {skipped[key]} งาน')
    lines.append(f'<b>ค้าง {len(jobs)} งาน</b>')
    # Reserve room for Discord's prefix. Never split an HTML tag or a group of IDs.
    shown = 0
    for line, size in _queue_lines(jobs):
        if len(('\n'.join(lines) + '\n' + line).encode('utf-16-le')) > 3600:
            lines.append(f'… ยังมีอีก {len(jobs)-shown} งาน')
            break
        lines.append(line)
        shown += size
    return '\n'.join(lines)
