"""Durable BearBit upload workflow, independent of browser/client SDKs."""
from copy import deepcopy
import hashlib
import os
import re
from pathlib import Path
import tempfile
import time
from upload_logging import log_event, safe_failure_detail
from torrent_store import infohash, stamp, UPLOAD_STATES as STATES, UPLOAD_HOLD_STATES as HOLD_STATES
from torrent_metainfo import (_extract_torrent_info_hash, payload_signature,
                              create_variant, verify_completed, UPLOAD_TARGETS,
                              upload_route_supported, valid_target_announce)

class UploadBlocked(ValueError):
    """A safe, operator-readable reason that contains no server response or secret."""


class DraftBlocked(UploadBlocked):
    """A completed form/category check left this specific job awaiting input."""
    def __init__(self, job):
        self.job = job
        issues = job.get('readiness', {}).get('category_issues')
        if issues:
            message = 'Category review requires attention: ' + ', '.join(issues)
        else:
            readiness = job.get('readiness', {})
            names = [str(name) for group in ('missing_fields', 'invalid_fields', 'unknown_fields', 'missing_confirmations')
                     for name in readiness.get(group, [])]
            message = 'Destination form is incomplete: ' + (', '.join(names) or 'inspect the job fields')
        super().__init__(message)


class UploadRejected(UploadBlocked):
    def __init__(self, code, title_limit=None):
        self.code, self.title_limit = code, title_limit
        super().__init__('Upload explicitly rejected by the website: ' + code)


class MetainfoTooLarge(UploadBlocked):
    pass


def validate_metainfo_size(size, spec):
    """Honor the live form's PHP MAX_FILE_SIZE before claiming or sending a POST."""
    limit = (spec or {}).get('max_file_size')
    if limit is None:
        return
    if type(limit) is not int or limit <= 0:
        raise UploadBlocked('Destination metainfo size limit is invalid')
    if size > limit:
        raise MetainfoTooLarge(f'Torrent metainfo exceeds destination limit: {size} > {limit} bytes; '
                            'a larger piece size requires rehashing the source files')


def repacked_source(job, source, *, candidate=None):
    """Accept changed piece hashes only via a bound creator artifact and exact file layout.

    This is not byte equality evidence: target data must still pass the full client
    recheck before resume. The original source identity remains unchanged.
    """
    evidence = job.get('repack')
    if not evidence:
        return source
    from torrent_metainfo import _extract_torrent_manifest, _decode_bencode_value
    if (not isinstance(evidence, dict) or evidence.get('provider') not in ('onlyone', 'qbittorrent', 'rutorrent', 'deluge')
            or evidence.get('source_hash') != job['source_hash']
            or evidence.get('source_signature') != job['content_group_id']
            or _extract_torrent_info_hash(source) != job['source_hash']
            or payload_signature(source) != job['content_group_id']):
        raise UploadBlocked('Rebuilt metainfo is not bound to the original source')
    candidate = Path(evidence['artifact']).read_bytes() if candidate is None else candidate
    if (_extract_torrent_info_hash(candidate) != evidence.get('candidate_hash')
            or payload_signature(candidate) != evidence.get('candidate_signature')):
        raise UploadBlocked('Rebuilt metainfo artifact changed')
    left, right = _extract_torrent_manifest(source), _extract_torrent_manifest(candidate)
    def layout(m):
        if any(f.get('is_padding') for f in m['files']):
            raise UploadBlocked('Metainfo rebuilding does not yet support padding files')
        return (m['root_name'], m['multi_file'], sorted((f['path'], f['size_bytes']) for f in m['files']))
    if layout(left) != layout(right):
        raise UploadBlocked('Rebuilt metainfo file paths or sizes differ from the source')
    a, _ = _decode_bencode_value(source)
    b, _ = _decode_bencode_value(candidate)
    if b[b'info'][b'piece length'] <= a[b'info'][b'piece length']:
        raise UploadBlocked('Torrent creator did not increase the piece size')
    return candidate


def known_payload_signatures(job, source):
    signatures = {job['content_group_id']}
    if job.get('repack'):
        if source is None:
            raise UploadBlocked('Rebuilt duplicate checks require the original source artifact')
        signatures.add(payload_signature(repacked_source(job, source)))
    return signatures


def create_job_variant(job, source, announce):
    return create_variant(repacked_source(job, source), job['target_site'], job['target_zone'],
                          job['target_category'], announce)


def publication_signature(job):
    # Preserve the expected signature of an older uncertain POST even when a
    # new candidate is prepared. Only claim_submission switches this binding.
    return job.get('submission_signature', job['content_group_id'])


def upload_title(job):
    from upload_titles import format_title, TitleError
    try:
        return format_title(job['metadata'], job['target_site'],
                            job.get('field_overrides', {}).get('title'))
    except TitleError as error:
        raise UploadBlocked(str(error)) from None


def upload_description(description):
    """Credit the source and uploader in the submitted text, without changing metadata."""
    if not isinstance(description, str) or not description.strip():
        raise UploadBlocked('Upload description is empty or invalid')
    footer = ('เครดิตต้นฉบับ: เว็บเพื่อนบ้าน'
              '\nอัปโหลดด้วยสคริปต์: [url=https://github.com/xiaolin1579/Universal-Auto-Pilot]'
              'Universal-Auto-Pilot[/url]')
    text = description.rstrip()
    return text if text.endswith(footer) else text + '\n\n' + footer


def upload_filename(job):
    from upload_titles import torrent_filename, TitleError
    try:
        override = job.get('field_overrides', {}).get('title')
        metadata = {'title': override} if override is not None else job['metadata']
        return torrent_filename(metadata, job['target_site'])
    except TitleError as error:
        raise UploadBlocked(str(error)) from None


ROUTES = UPLOAD_TARGETS
PUBLISH_CONFIRMATIONS = {'DEDBIT': {'ack2', 'ack4'}, 'BITSUSE': {'ack2'},
                         'TORRENTDD': {'cf1', 'cf2'}}
# Read-only lookups for a listing that appeared after a POST. They never rearm
# or repeat publication; an operator must still explicitly confirm a resend.
MAX_PUBLICATION_RECONCILIATIONS = 6


def duplicate_block_reason(evidence, site):
    """Log only controlled result codes and a numeric listing ID, never raw URLs."""
    listing = evidence.get('listing') or {}
    torrent_id = str(listing.get('torrent_id', '')) if isinstance(listing, dict) else ''
    destination = site if site in PUBLISH_CONFIRMATIONS else 'destination'
    match = ' (' + destination + ' #' + torrent_id + ')' if re.fullmatch(r'[0-9]{1,20}', torrent_id) else ''
    if evidence.get('status') == 'duplicate':
        return 'Duplicate payload already exists' + match
    if evidence.get('status') == 'possible_duplicate':
        return 'Possible duplicate payload requires review' + match
    reasons = {
        'page_budget_exceeded': 'page budget exceeded',
        'candidate_budget_exceeded': 'candidate budget exceeded',
        'search_page_unverified': 'search page could not be verified',
        'unrecognized_result_row': 'result row could not be parsed',
        'empty_result_section_unverified': 'empty result section could not be verified',
        'pagination_query_unverified': 'pagination filters could not be verified',
    }
    reason = reasons.get(evidence.get('reason'), 'results could not be fully verified')
    return 'Duplicate search incomplete: ' + reason


def publication_failure(adapter, error):
    """Persist controlled diagnostics; never store exception text or full URLs."""
    context = getattr(adapter, '_publication_context', None)
    context = context if isinstance(context, dict) else {}
    stages = {'prepare_submit', 'submit', 'await_result', 'resolve_listing'}
    paths = {'/upload.php', '/bs_upload.php', '/takeupload.php', '/browse.php', '/bs_browse.php', '/profile.php',
             '/details.php', '/bs_details.php', '/login.php', '/bs_login.php'}
    codes = {'title_too_long', 'upload_failed_unclassified'}
    failure = {'response_code': context.get('response_code') if context.get('response_code') in codes else 'unknown',
               'stage': context.get('stage') if context.get('stage') in stages else 'unknown',
               'page_path': context.get('page_path') if context.get('page_path') in paths else 'unknown',
               'error_type': type(error).__name__, 'checked_at': stamp()}
    detail = safe_failure_detail(context.get('failure_detail'))
    if detail:
        failure['failure_detail'] = detail
    return failure


def is_rechecking_state(state):
    return str(state).lower().replace(' ', '').replace('_', '').startswith(('checking', 'queuedforchecking'))


def request_recheck(client, target):
    result = client.recheck(target)
    if isinstance(result, dict):
        if result.get('accepted') is not True or type(result.get('observed')) is not bool:
            raise UploadBlocked('Client recheck acknowledgement invalid')
        return result['observed']
    if result is not True:
        raise RuntimeError('Recheck request not confirmed')
    return False


def check_reuse_space(client):
    guard = getattr(client, 'check_reuse_space', None)
    if callable(guard):
        try:
            guard()
        except ValueError as exc:
            raise UploadBlocked(str(exc)) from None


def select_rules(rules, metadata):
    """Select one explicit category rule per destination for a verified source."""
    zone = metadata.get('zone')
    if zone not in ROUTES or metadata.get('zone_verified') is not True or metadata.get('site') != 'BEARBIT':
        raise UploadBlocked('BearBit zone is not verified')
    matches = [r for r in rules if isinstance(r, dict) and r.get('enable') is True
               and r.get('source_zone') == zone
               and str(r.get('source_category')) == str(metadata.get('category'))]
    if not matches:
        raise UploadBlocked('An explicit category rule is required for this BearBit category')
    destinations = set()
    for rule in matches:
        site = rule.get('target_site')
        if (site in destinations or not upload_route_supported(site, zone, rule.get('target_category'))):
            raise UploadBlocked('Exactly one supported category rule per destination is required')
        destinations.add(site)
        if not isinstance(rule.get('fields', {}), dict) or not isinstance(rule.get('confirmations', {}), dict):
            raise UploadBlocked('Category fields and confirmations must be dictionaries')
        allowed = {'cf1', 'cf2'} if site == 'TORRENTDD' else {'ack2', 'ack4'}
        if (set(rule.get('confirmations', {})) - allowed
                or any(type(value) is not bool for value in rule.get('confirmations', {}).values())):
            raise UploadBlocked('Only factual website confirmations can be configured')
        if set(rule) - {'enable', 'source_zone', 'source_category', 'target_site', 'target_category',
                        'fields', 'confirmations', 'short_description'}:
            raise UploadBlocked('Unsupported category rule fields')
    return deepcopy(matches)


def select_rule(rules, metadata, target_site=None):
    matches = select_rules(rules, metadata)
    if target_site is not None:
        matches = [rule for rule in matches if rule['target_site'] == str(target_site).upper()]
    if len(matches) != 1:
        raise UploadBlocked('Select an explicit destination when multiple upload rules match')
    return matches[0]


def effective_rule(job):
    rule = deepcopy(job['rule'])
    overrides = job.get('field_overrides', {})
    for key in ('fields', 'confirmations'):
        rule.setdefault(key, {}).update(overrides.get(key, {}))
    if job.get('target_site') == 'TORRENTDD':
        rule['fields'].setdefault('poster', job.get('metadata', {}).get('picture', ''))
    return rule


def compatible_prepared_rule(job, rules):
    """Allow a corrected default only when the job already uses that exact value."""
    if (job.get('state') != 'prepared' or job.get('submission_started_at')
            or job.get('publication_retry') or job.get('publication_history')):
        return None
    old = job['rule']
    try:
        active = select_rule(rules, job['metadata'], job['target_site'])
    except UploadBlocked:
        return None
    previous, fields = old.get('fields', {}), active.get('fields', {})
    if (not isinstance(previous, dict) or previous.keys() != fields.keys()
            or {**old, 'fields': fields} != active
            or str(active['target_category']) != job['target_category']):
        return None
    changed = {k for k in fields if fields[k] != previous[k]}
    overrides = job.get('field_overrides', {}).get('fields', {})
    if not changed or not all(k in overrides and overrides[k] == fields[k] for k in changed):
        return None
    return active


def write_artifact(directory, job_id, kind, content, filename=None):
    directory = Path(directory).resolve(); directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if filename is not None:
        if (not re.fullmatch(r'[0-9a-f]{64}', job_id) or kind not in {'source', 'prepared', 'submission', 'canonical', 'repacked', 'creator-result'}
                or filename in {'.', '..'} or not filename.endswith('.torrent')
                or re.search(r'[/\\\x00-\x1f]', filename)):
            raise UploadBlocked('Invalid upload artifact path')
        root = directory
        directory = root / job_id / kind
        if ((root / job_id).is_symlink() or directory.is_symlink()
                or not directory.resolve().is_relative_to(root)):
            raise UploadBlocked('Artifact directory escapes its upload root')
        (root / job_id).mkdir(exist_ok=True, mode=0o700)
        directory.mkdir(exist_ok=True, mode=0o700)
        path = directory / filename
    else:
        path = directory / (job_id + '.' + kind + '.torrent')
    fd, tmp = tempfile.mkstemp(dir=directory)
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(content); handle.flush(); os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)
    return str(path)


class UploadLedger:
    def __init__(self, store, artifacts):
        self.store, self.artifacts = store, artifacts

    def prepare(self, source, inventory, files, metadata, rule, announce, readiness=None, form_schema=None):
        manifest = verify_completed(source, inventory, files)
        if metadata.get('infohash') != manifest['info_hash'] or metadata.get('site') != 'BEARBIT':
            raise UploadBlocked('BearBit metadata does not match this source hash')
        select_rule([rule], metadata)
        if not metadata.get('title') or not metadata.get('description') or not metadata.get('details_url'):
            raise UploadBlocked('BearBit primary metadata incomplete')
        signature = payload_signature(source)
        key_text = ':'.join((manifest['info_hash'], rule['target_site'], metadata['zone'], str(rule['target_category'])))
        key = hashlib.sha256(key_text.encode()).hexdigest()
        variant = create_variant(source, rule['target_site'], metadata['zone'], rule['target_category'], announce)
        variant_hash = _extract_torrent_info_hash(variant)
        if readiness is not None and type(readiness.get('ready')) is not bool:
            raise UploadBlocked('Invalid draft readiness')
        job = {'id': key, 'state': 'draft' if readiness and not readiness['ready'] else 'prepared', 'source_hash': manifest['info_hash'],
               'source_site': 'BEARBIT', 'source_zone': metadata['zone'], 'source_node': inventory['node'],
               'save_path': inventory['save_path'], 'target_site': rule['target_site'],
               'target_zone': metadata['zone'], 'target_category': str(rule['target_category']),
               'content_group_id': signature, 'prepared_hash': variant_hash,
               'metadata': deepcopy(metadata), 'rule': deepcopy(rule), 'created_at': stamp(), 'updated_at': stamp()}
        try:
            validate_metainfo_size(len(variant), form_schema)
        except MetainfoTooLarge:
            job['metainfo_preflight'] = {'status': 'blocked', 'code': 'metainfo_too_large',
                'variant_bytes': len(variant), 'max_file_size': form_schema['max_file_size']}
        if readiness is not None:
            job['readiness'] = deepcopy(readiness)
        if form_schema is not None:
            job['form_schema'] = {k: deepcopy(form_schema[k]) for k in ('fields', 'acknowledgements', 'max_file_size') if k in form_schema}
        def apply(data):
            old = data['upload_jobs'].get(key)
            if old:
                if ((old.get('repack_request') and not old.get('repack'))
                        or (old.get('repack') and old['state'] != 'cancelled')):
                    # Re-parsing source metadata must not erase a durable provider request
                    # or replace its verified candidate with the original oversized torrent.
                    return deepcopy(old)
                if old['state'] not in ('draft', 'prepared', 'cancelled'):
                    return deepcopy(old)
                if (old['state'] != 'cancelled' and old['rule'] == job['rule']
                        and old.get('readiness') == job.get('readiness')
                        and old['save_path'] == job['save_path'] and old['source_node'] == job['source_node']
                        and old.get('metadata') == job.get('metadata')):
                    return deepcopy(old)
                if old['rule'] == job['rule'] and old.get('field_overrides') and job.get('form_schema'):
                    from upload_sites import form_readiness
                    job['field_overrides'] = deepcopy(old['field_overrides'])
                    job['readiness'] = form_readiness(job['form_schema'], effective_rule(job))
                    job['state'] = 'prepared' if job['readiness']['ready'] else 'draft'
                job['created_at'] = old['created_at']
                job['prepare_revision'] = old.get('prepare_revision', 1) + 1
                for field in ('publication_history', 'publication_retry', 'publication_retry_check', 'publication_check'):
                    if field in old:
                        job[field] = deepcopy(old[field])
            if any(j['id'] != key and j['source_hash'] == job['source_hash'] and j['target_site'] == job['target_site']
                   and j['state'] != 'cancelled' for j in data['upload_jobs'].values()):
                raise UploadBlocked('This source already has a job on this destination')
            # Write before the ledger pointer, under its lock; never overwrite a published artifact.
            filename = upload_filename(job)
            job['source_artifact'] = write_artifact(self.artifacts, key, 'source', source, filename)
            job['prepared_artifact'] = write_artifact(self.artifacts, key, 'prepared', variant, filename)
            data['upload_jobs'][key] = job
            group = data['content_groups'].setdefault(signature, {'id': signature, 'hashes': [], 'primary_site': 'BEARBIT'})
            if job['source_hash'] not in group['hashes']: group['hashes'].append(job['source_hash'])
            for row in data['torrents']:
                if infohash(row['client_info'].get('hash')) == job['source_hash']:
                    row['content_group_id'] = signature
            return deepcopy(job)
        return self.store.update(apply)

    def get(self, key):
        return deepcopy(self.store.read()['upload_jobs'][key])

    def review(self, key):
        job = self.get(key)
        public = {k: deepcopy(job[k]) for k in (
            'id', 'state', 'source_hash', 'source_site', 'source_zone', 'source_node',
            'target_site', 'target_zone', 'target_category', 'content_group_id', 'prepared_hash',
            'metadata', 'rule', 'readiness', 'form_schema', 'duplicate_check',
            'source_verified_at', 'field_overrides', 'created_at', 'updated_at', 'target_hash', 'listing', 'seed_recovery',
            'notifications', 'submission_started_at', 'last_publication_failure',
            'publication_history', 'publication_retry', 'publication_retry_check', 'publication_check',
            'publication_resolution', 'submission_signature', 'metainfo_preflight', 'duplicate_resolution',
            'canonical_verification', 'cancellation',
            'category_review', 'category_corrections', 'category_auto_fields', 'retention_check') if k in job}
        if job.get('repack'):
            public['repack'] = {k: deepcopy(job['repack'][k]) for k in (
                'provider', 'source_hash', 'candidate_hash', 'candidate_signature', 'checked_at')}
        if job.get('repack_request'):
            public['repack_request'] = {k: job['repack_request'].get(k)
                                       for k in ('provider', 'piece_size', 'claimed_at')}
        if job.get('classification'):
            from upload_classifier import input_fingerprint
            public['classification'] = deepcopy(job['classification'])
            public['classification']['stale'] = input_fingerprint(job) != job['classification'].get('job_fingerprint')
        if job.get('category_review'):
            from upload_classifier import input_fingerprint
            public['category_review']['stale'] = input_fingerprint(job) != job['category_review'].get('job_fingerprint')
        public['target_title'] = upload_title(job)
        public['torrent_filename'] = upload_filename(job)
        public['effective_fields'] = effective_rule(job).get('fields', {})
        public['effective_confirmations'] = effective_rule(job).get('confirmations', {})
        # Artifact files contain announce credentials; expose only their content identity.
        return public

    def save_classification(self, key, report):
        from upload_classifier import input_fingerprint
        if (not isinstance(report, dict) or report.get('version') != 1 or report.get('job_id') != key
                or report.get('applied') is not False or not isinstance(report.get('suggestions'), list)):
            raise UploadBlocked('Invalid classification report')
        def apply(data):
            job = data['upload_jobs'][key]
            if job['state'] not in ('draft', 'prepared'):
                raise UploadBlocked('Only unsubmitted jobs may save classification suggestions')
            if input_fingerprint(job) != report.get('job_fingerprint'):
                raise UploadBlocked('Job changed during classification; analyze it again')
            job['classification'] = {**deepcopy(report), 'saved': True, 'checked_at': stamp()}
        self.store.update(apply)

    def configure_job(self, key, changes):
        if not isinstance(changes, dict) or set(changes) - {'fields', 'confirmations', 'title'}:
            raise UploadBlocked('Job configuration accepts only fields, confirmations and display title')
        if any(not isinstance(v, dict) for k, v in changes.items() if k != 'title'):
            raise UploadBlocked('Job overrides must be dictionaries')
        def apply(data):
            from upload_sites import form_readiness
            job = data['upload_jobs'][key]
            if job['state'] not in ('draft', 'prepared') or not job.get('form_schema'):
                raise UploadBlocked('Only an unsubmitted job with a known form can be configured')
            fields = changes.get('fields', {})
            confirmations = changes.get('confirmations', {})
            allowed_ack = set(job['form_schema']['acknowledgements']) - {'ack3'}
            if set(fields) - set(job['form_schema']['fields']):
                raise UploadBlocked('Unknown destination field in job override')
            if set(confirmations) - allowed_ack or any(type(v) is not bool for v in confirmations.values()):
                raise UploadBlocked('Only the factual form confirmations can be configured')
            overrides = job.setdefault('field_overrides', {})
            for section, values in changes.items():
                if section == 'title':
                    if not isinstance(values, str) or not values.strip():
                        raise UploadBlocked('Display title must be nonempty text')
                    overrides['title'] = values
                else:
                    overrides.setdefault(section, {}).update(deepcopy(values))
            for field in fields:
                job.get('category_auto_fields', {}).pop(field, None)
            upload_title(job)
            readiness = form_readiness(job['form_schema'], effective_rule(job))
            if readiness['invalid_fields']:
                raise UploadBlocked('Invalid destination field value in job override')
            job.update(readiness=readiness, state='prepared' if readiness['ready'] else 'draft', updated_at=stamp())
        self.store.update(apply)
        return self.review(key)

    def refresh_prepared_rule(self, expected, rules):
        def apply(data):
            current = data['upload_jobs'][expected['id']]
            replacement = compatible_prepared_rule(current, rules)
            if replacement is None or not self.same_configuration(current, expected):
                raise UploadBlocked('Prepared job or category rule changed during refresh')
            current.update(rule=replacement, updated_at=stamp())
            return deepcopy(current)
        return self.store.update(apply)

    def confirm_for_publish(self, key):
        """Called only when the operator explicitly enables publication.

        ack3 is derived from a fresh duplicate check by the worker, never here.
        Keep the stored rule intact so disabling/changing it still blocks jobs.
        """
        job = self.get(key)
        if job['state'] not in ('draft', 'prepared') or not job.get('form_schema'):
            raise UploadBlocked('Only an unsubmitted job with a known form can be confirmed')
        factual = set(job['form_schema']['acknowledgements']) - {'ack3'}
        if not factual <= PUBLISH_CONFIRMATIONS.get(job['target_site'], set()):
            raise UploadBlocked('Destination confirmations changed; inspect the upload form')
        return self.configure_job(key, {'confirmations': {name: True for name in factual}})

    def transition(self, key, expected, state, **fields):
        if state not in STATES:
            raise UploadBlocked('Invalid upload state')
        def apply(data):
            job = data['upload_jobs'][key]
            if job['state'] not in expected:
                raise UploadBlocked('Upload state changed; refusing repeated action')
            if state == 'cancelled' and job.get('repack_request') and not job.get('repack'):
                raise UploadBlocked('Resolve the OnlyOne maker request before releasing source protection')
            job.update(fields, state=state, updated_at=stamp())
            return deepcopy(job)
        return self.store.update(apply)

    @staticmethod
    def same_configuration(current, expected):
        keys = ('source_hash', 'source_node', 'save_path', 'prepared_hash', 'metadata', 'rule',
                'field_overrides', 'publication_retry', 'repack', 'repack_request')
        return all(current.get(k) == expected.get(k) for k in keys)

    def claim_submission(self, key, expected, evidence):
        def apply(data):
            current = data['upload_jobs'][key]
            if current['state'] != 'prepared' or not self.same_configuration(current, expected):
                raise UploadBlocked('Job configuration changed during preflight; check the job again')
            current.update(state='submitting', duplicate_check={**evidence, 'checked_at': stamp()},
                           submission_signature=(expected.get('repack') or {}).get('candidate_signature', expected['content_group_id']),
                           submission_started_at=stamp(), updated_at=stamp())
            if current.get('publication_retry', {}).get('manual_publish_required') is True:
                current['publication_retry'].update(manual_publish_required=False, consumed_at=stamp())
        self.store.update(apply)

    def record_publication_retry(self, key, expected, evidence, spec):
        """Keep an uncertain attempt's history; only a complete clear search can rearm it.

        Re-armed jobs require an explicit CLI publish; the scheduler must not send them.
        """
        def apply(data):
            current = data['upload_jobs'][key]
            if (current['state'] != 'publication_uncertain' or current.get('listing') or current.get('target_hash')
                    or current.get('updated_at') != expected.get('updated_at')
                    or not self.same_configuration(current, expected)):
                raise UploadBlocked('Uncertain job changed during retry checks; inspect it again')
            checked_at = stamp()
            current['publication_retry_check'] = {**deepcopy(evidence), 'checked_at': checked_at}
            if evidence.get('status') == 'clear' and evidence.get('complete') is True:
                attempt = {field: deepcopy(current[field]) for field in (
                    'state', 'submission_started_at', 'submission_signature', 'last_publication_failure', 'last_submission_failure',
                    'duplicate_check') if field in current}
                attempt.update(resolution='operator_confirmed_not_published', resolved_at=checked_at)
                current.setdefault('publication_history', []).append(attempt)
                current.update(state='prepared' if spec['readiness']['ready'] else 'draft',
                    readiness=deepcopy(spec['readiness']), source_verified_at=checked_at,
                    form_schema={k: deepcopy(spec[k]) for k in ('fields', 'acknowledgements', 'max_file_size') if k in spec},
                    duplicate_check=deepcopy(current['publication_retry_check']),
                    publication_retry={'method': 'operator_checked_my_uploads', 'confirmed_at': checked_at,
                                       'manual_publish_required': True})
                for field in ('submission_started_at', 'submission_signature', 'last_publication_failure', 'last_submission_failure'):
                    current.pop(field, None)
            current['updated_at'] = checked_at
            return deepcopy(current)
        return self.store.update(apply)

    def close_uncertain_offline(self, key, expected, *, evidence):
        """Close an uncertain POST when the live source is gone and no listing exists.

        This is an explicit terminal resolution for stale jobs. It never posts,
        adds, resumes or deletes anything; the operator confirmation and offline
        artifact evidence are retained in the ledger for audit.
        """
        if not isinstance(evidence, dict) or evidence.get('method') != 'artifact_and_read_only_site_check':
            raise UploadBlocked('Offline closure requires artifact and read-only site evidence')
        if evidence.get('publication_retry_attempted') is not False:
            raise UploadBlocked('Offline closure must not repeat a publication attempt')

        def apply(data):
            current = data['upload_jobs'][key]
            if (current['state'] != 'publication_uncertain' or current.get('listing')
                    or current.get('target_hash') or current.get('updated_at') != expected.get('updated_at')
                    or not self.same_configuration(current, expected)):
                raise UploadBlocked('Uncertain job changed; inspect it again')
            checked = stamp()
            attempt = {field: deepcopy(current[field]) for field in (
                'state', 'submission_started_at', 'submission_signature', 'last_publication_failure',
                'publication_check') if field in current}
            attempt.update(resolution='operator_confirmed_not_published_offline',
                           resolved_at=checked, evidence=deepcopy(evidence))
            current.setdefault('publication_history', []).append(attempt)
            current['publication_resolution'] = {
                'resolution': attempt['resolution'], 'resolved_at': checked,
                'evidence': deepcopy(evidence)}
            current.update(state='cancelled', updated_at=checked)
            return deepcopy(current)
        return self.store.update(apply)

    def record_publication_check(self, key, expected, found):
        """Count bounded, read-only attempts to find a listing from an earlier POST."""
        def apply(data):
            current = data['upload_jobs'][key]
            if (current['state'] != 'publication_uncertain' or current.get('listing') or current.get('target_hash')
                    or current.get('updated_at') != expected.get('updated_at')
                    or not self.same_configuration(current, expected)):
                raise UploadBlocked('Uncertain job changed while checking its publication; inspect it again')
            checked_at = stamp()
            previous = current.get('publication_check') or {}
            attempts = previous.get('attempts') if type(previous.get('attempts')) is int else 0
            current['publication_check'] = {'attempts': attempts + 1, 'found': found is True,
                                            'checked_at': checked_at}
            current['updated_at'] = checked_at
            return deepcopy(current)
        return self.store.update(apply)

    def record_check(self, key, expected, evidence, readiness=None):
        def apply(data):
            current = data['upload_jobs'][key]
            if current['state'] not in ('draft', 'prepared') or not self.same_configuration(current, expected):
                raise UploadBlocked('Job configuration changed while it was being checked')
            current['duplicate_check'] = {**evidence, 'checked_at': stamp()}
            if readiness is not None:
                current.update(readiness=readiness, state='prepared' if readiness['ready'] else 'draft',
                               source_verified_at=stamp())
            current['updated_at'] = stamp()
        self.store.update(apply)

    def record_publication(self, key, listing):
        if not str(listing.get('torrent_id', '')).isdigit() or not listing.get('details_url'):
            raise UploadBlocked('Publication has no verified listing identity')
        return self.transition(key, {'submitting', 'publication_uncertain'}, 'published', listing=listing)

    def cancel_other_duplicate(self, key, expected):
        """Cancel only a never-submitted queue entry with fresh verified ownership."""
        from upload_ownership import confirmed_other_duplicate
        from upload_sites import listing_identity
        def apply(data):
            current = data['upload_jobs'][key]
            evidence = current.get('duplicate_check') or {}
            if (current['state'] not in ('draft', 'prepared')
                    or current.get('updated_at') != expected.get('updated_at')
                    or not self.same_configuration(current, expected)
                    or evidence != expected.get('duplicate_check')
                    or not confirmed_other_duplicate(evidence)
                    or any(current.get(k) for k in ('listing', 'target_hash', 'submission_started_at',
                                                    'publication_history', 'publication_retry', 'repack_request', 'repack'))):
                raise UploadBlocked('Only a verified other-uploader duplicate without publication history can be cancelled')
            listing = evidence.get('listing') or {}
            if listing_identity(current['target_site'], listing.get('details_url')) != listing:
                raise UploadBlocked('Duplicate destination listing identity changed')
            checked = stamp()
            current.update(state='cancelled', updated_at=checked,
                cancellation={'reason': 'duplicate_existing_other_uploader', 'checked_at': checked,
                              'listing': deepcopy(listing), 'ownership': deepcopy(evidence['ownership'])})
            return deepcopy(current)
        return self.store.update(apply)

    @staticmethod
    def _adoptable_canonical_row(data, job, listing, target):
        """Find an exact destination mapping that may be adopted during verification."""
        site = job['target_site']
        tid = str(listing.get('torrent_id', ''))
        url = str(listing.get('details_url', ''))
        if not tid.isdigit() or not url:
            return None
        record = data['site_records'].get(site + ':' + tid)
        if not record or infohash(record.get('infohash')) != target:
            return None
        evidence = record.get('binding_evidence') or {}
        if evidence.get('method') not in ('verified_mapping_listing', 'authenticated_upload_canonical_torrent'):
            return None
        labels = {site.upper()}
        if site in ('BITSUSE', 'DEDBIT'):
            labels.update(('BITSUSE', 'DEDBIT'))
        for row in data['torrents']:
            if infohash(row.get('client_info', {}).get('hash')) != target:
                continue
            if row.get('content_group_id') not in (None, job['content_group_id']):
                continue
            if (row.get('source_site') != site or row.get('source_site_verified') is not True
                    or row.get('source_zone_id') != job['target_zone']
                    or row.get('source_zone_verified') is not True):
                continue
            if str(row.get('torrent_id', '')) != tid or str(row.get('details_url', '')) != url:
                continue
            matching = False
            for entry in row.get('site_listings', []):
                label = str(entry.get('site_key') or entry.get('site_group') or '').upper()
                if (entry.get('verified') is True and label in labels
                        and str(entry.get('torrent_id', '')) == tid
                        and infohash(entry.get('infohash')) == target
                        and str(entry.get('details_url', '')) == url):
                    matching = True
                    break
            if matching:
                return row
        return None

    def accept_canonical(self, key, content):
        job = self.get(key); target = _extract_torrent_info_hash(content)
        if payload_signature(content) != publication_signature(job) or target == job['source_hash']:
            raise UploadBlocked('Published torrent payload differs, or hash is unchanged')
        # Only destination announce hosts; source credentials must not reach the client.
        from torrent_metainfo import _extract_torrent_manifest
        from torrent_metainfo import _decode_bencode_value
        decoded, _ = _decode_bencode_value(content)
        if decoded[b'info'].get(b'private') != 1 or any(k in decoded for k in (b'url-list', b'httpseeds', b'nodes')):
            raise UploadBlocked('Canonical torrent is not private or contains alternate data sources')
        urls = _extract_torrent_manifest(content)['announce_urls']
        if not urls or any(not valid_target_announce(job['target_site'], url) for url in urls):
            raise UploadBlocked('Canonical torrent has an unrecognized tracker')
        def apply(data):
            current = data['upload_jobs'][key]
            if current['state'] not in {'published', 'verification_failed'}:
                raise UploadBlocked('Canonical verification is not allowed in this state')
            group = data['content_groups'][job['content_group_id']]
            listing = current.get('listing') or {}
            site = job['target_site']; tid = str(listing.get('torrent_id', ''))
            if not tid.isdigit() or not listing.get('details_url'):
                raise UploadBlocked('Canonical verification has no verified listing identity')
            site_key = site + ':' + tid
            adopted = self._adoptable_canonical_row(data, job, listing, target)
            if adopted is None and (target in group['hashes'] or any(
                    infohash(r.get('client_info', {}).get('hash')) == target for r in data['torrents'])):
                raise UploadBlocked('Canonical hash already belongs to another source or variant')
            for other_key, other in data['upload_jobs'].items():
                if other_key == key or other.get('state') == 'cancelled':
                    continue
                if (infohash(other.get('target_hash')) == target
                        or (other.get('target_site') == site
                            and str((other.get('listing') or {}).get('torrent_id', '')) == tid)):
                    raise UploadBlocked('Canonical hash or listing already belongs to another upload job')
            previous = data['site_records'].get(site_key)
            if previous:
                if infohash(previous.get('infohash')) not in (None, target):
                    raise UploadBlocked('Listing already has another infohash')
            else:
                previous = {'site': site, 'torrent_id': tid, 'infohash': target,
                    'legacy_state': {'hash': target, 'name': job['metadata']['title'],
                                     'url': listing['details_url']},
                    'obligations': {k: {'status': 'unknown'} for k in ('hr', 'quest_seed')}}
                data['site_records'][site_key] = previous
            if infohash(previous.get('infohash')) is None:
                previous['infohash'] = target
            checked_at = stamp()
            current.update(state='verified', target_hash=target, updated_at=checked_at,
                canonical_artifact=write_artifact(self.artifacts, key, 'canonical', content, upload_filename(job)),
                canonical_verification={'method': 'adopted_existing_verified_mapping' if adopted else 'new_authenticated_torrent',
                                        'checked_at': checked_at, 'target_hash': target, 'listing': deepcopy(listing)})
            if target not in group['hashes']:
                group['hashes'].append(target)
            if adopted is not None:
                if adopted.get('content_group_id') is None:
                    adopted['content_group_id'] = job['content_group_id']
                variant = adopted.setdefault('variant_info', {})
                variant.update(role='uploaded_variant', original_infohash=job['source_hash'],
                               target_site=site, target_zone_id=job['target_zone'], verified=True)
                for entry in adopted.get('site_listings', []):
                    if (str(entry.get('site_key') or '').upper() == site.upper()
                            and str(entry.get('torrent_id', '')) == tid):
                        entry['infohash'] = target
                        entry['verified'] = True
            else:
                data['torrents'].append({'client_info': {'hash': target, 'name': job['metadata']['title']},
                    'content_group_id': job['content_group_id'], 'source_site': site, 'source_site_verified': True,
                    'source_zone_id': job['target_zone'], 'source_zone_verified': True,
                    'source_zone_evidence': {'method': 'authenticated_upload_canonical_torrent',
                        'details_url': listing['details_url'], 'verified_at': checked_at},
                    'variant_info': {'role': 'uploaded_variant', 'original_infohash': job['source_hash'],
                        'target_site': site, 'target_zone_id': job['target_zone'], 'verified': True},
                    'site_listings': [{'site_key': site, 'torrent_id': tid, 'details_url': listing['details_url'],
                                       'zone_id': job['target_zone'], 'verified': True}], 'node_locations': []})
            return deepcopy(current)
        return self.store.update(apply)


class UploadWorker:
    """Adapters must supply live metadata/duplicate evidence, never optimistic fallbacks."""
    def __init__(self, ledger, *, enable_publish=False, category_review=None):
        self.ledger = ledger
        self.enable_publish = enable_publish is True
        self.category_review = deepcopy(category_review or {})

    async def review_categories(self, key, adapter, client):
        from upload_recovery import verified_source
        from category_review import review_categories
        import asyncio
        job = self.ledger.get(key)
        from upload_classifier import origin_requires_review
        if origin_requires_review(job):
            from category_review import block_origin
            return await asyncio.to_thread(block_origin, self.ledger, job)
        source = await asyncio.to_thread(verified_source, job, client)
        spec = await adapter.load_form(job, require_ready=False)
        return await review_categories(self.ledger, key, spec, source, self.category_review,
            self.category_review.get('cache_dir', Path(self.ledger.artifacts).parent / '.metadata_cache'))

    async def variant(self, job, source, spec, client):
        variant = create_job_variant(job, source, spec['announce'])
        log_event('stage', job, stage='metainfo_size', metainfo_bytes=len(variant), max_file_size=spec.get('max_file_size'))
        try:
            validate_metainfo_size(len(variant), spec)
        except MetainfoTooLarge:
            import asyncio
            from torrent_repack import rebuild_metainfo
            log_event('stage', job, stage='repack_metainfo')
            job = await asyncio.to_thread(rebuild_metainfo, self.ledger, job['id'], client, spec)
            variant = create_job_variant(job, source, spec['announce'])
            validate_metainfo_size(len(variant), spec)
        return job, variant

    async def check_job(self, key, adapter, client):
        """Inspect a draft/prepared job without any publication or client mutation."""
        job = self.ledger.get(key)
        if job['state'] not in ('draft', 'prepared'):
            raise UploadBlocked('Only an unsubmitted job can be checked')
        if self.category_review.get('enable') is True:
            job = await self.review_categories(key, adapter, client)
            if job['category_review']['issues']:
                return self.ledger.review(key)
        log_event('stage', job, stage='check_source')
        self.ledger.record_check(key, job, {'status': 'unknown', 'complete': False, 'reason': 'check_in_progress'})
        live = client.inventory(job['source_hash'])
        if client.name != job['source_node'] or live.get('save_path') != job['save_path']:
            raise UploadBlocked('Source client or save path changed')
        verify_completed(Path(job['source_artifact']).read_bytes(), live, client.files(job['source_hash']))
        log_event('stage', job, stage='load_form')
        spec = await adapter.load_form(job, require_ready=False)
        variant = create_job_variant(job, Path(job['source_artifact']).read_bytes(), spec['announce'])
        validate_metainfo_size(len(variant), spec)
        log_event('stage', job, stage='duplicate_check')
        evidence = await adapter.check_duplicates(job)
        if isinstance(evidence, dict):
            log_event('duplicate_result', job, status=evidence.get('status'), complete=evidence.get('complete'),
                      pages=evidence.get('pages'), candidates_checked=evidence.get('candidates_checked'), reason=evidence.get('reason'))
        self.ledger.record_check(key, job, evidence, readiness=spec['readiness'])
        return self.ledger.review(key)

    async def retry_publication(self, key, adapter, client, *, confirmed_not_published=False):
        """Operator confirmed My Uploads is empty; revalidate without posting or adding torrents."""
        job = self.ledger.get(key)
        if confirmed_not_published is not True:
            raise UploadBlocked('Confirm the job is absent from destination My Uploads before retrying')
        if job['state'] != 'publication_uncertain' or job.get('listing') or job.get('target_hash'):
            raise UploadBlocked('Only an uncertain publication without a recorded listing can be retried')
        live = client.inventory(job['source_hash'])
        if client.name != job['source_node'] or live.get('save_path') != job['save_path']:
            raise UploadBlocked('Source client or save path changed; cannot authorize a retry')
        log_event('stage', job, stage='check_source')
        source = Path(job['source_artifact']).read_bytes()
        verify_completed(source, live, client.files(job['source_hash']))
        if payload_signature(source) != job['content_group_id']:
            raise UploadBlocked('Source payload no longer matches the uncertain job')
        log_event('stage', job, stage='load_form')
        spec = await adapter.load_form(job, require_ready=False)
        if not isinstance(spec.get('readiness'), dict) or type(spec['readiness'].get('ready')) is not bool:
            raise UploadBlocked('Destination form readiness could not be verified')
        job, variant = await self.variant(job, source, spec, client)
        if _extract_torrent_info_hash(variant) != job['prepared_hash']:
            raise UploadBlocked('Prepared variant no longer matches the uncertain job')
        log_event('stage', job, stage='duplicate_check')
        evidence = await adapter.check_duplicates(job)
        if isinstance(evidence, dict):
            log_event('duplicate_result', job, status=evidence.get('status'), complete=evidence.get('complete'),
                      pages=evidence.get('pages'), candidates_checked=evidence.get('candidates_checked'), reason=evidence.get('reason'))
        if not isinstance(evidence, dict):
            raise UploadBlocked('Duplicate search returned invalid evidence')
        result = self.ledger.record_publication_retry(key, job, evidence, spec)
        log_event('state_change', result, stage='retry_check')
        if evidence.get('status') != 'clear' or evidence.get('complete') is not True:
            raise UploadBlocked(duplicate_block_reason(evidence, job['target_site']))
        return result

    async def reconcile_publication(self, key, adapter):
        """Recover a late-appearing listing after an uncertain POST without posting again."""
        job = self.ledger.get(key)
        if (job['state'] != 'publication_uncertain' or job.get('listing') or job.get('target_hash')):
            raise UploadBlocked('Only an uncertain publication without a recorded listing can be reconciled')
        check = job.get('publication_check') or {}
        attempts = check.get('attempts') if type(check.get('attempts')) is int else 0
        if attempts >= MAX_PUBLICATION_RECONCILIATIONS:
            raise UploadBlocked('Automatic publication checks are exhausted; inspect the destination manually')
        listing = await adapter.resolve_publication(job)
        self.ledger.record_publication_check(key, job, bool(listing))
        if not listing:
            raise UploadBlocked('Publication result is still unconfirmed; no POST was repeated')
        log_event('state_change', job, stage='publication_reconciled', listing_id=listing.get('torrent_id'))
        self.ledger.record_publication(key, listing)
        return await self.verify_publication(key, adapter)

    async def publish(self, key, adapter, client, *, allow_manual_retry=False):
        job = self.ledger.get(key)
        if job.get('publication_retry', {}).get('manual_publish_required') is True and allow_manual_retry is not True:
            raise UploadBlocked('Publication retry requires an explicit CLI publish command')
        if self.category_review.get('enable') is True and job['state'] in ('draft', 'prepared'):
            job = await self.review_categories(key, adapter, client)
            if job['category_review']['issues']:
                raise DraftBlocked(job)
        if self.enable_publish and job['state'] in ('draft', 'prepared'):
            self.ledger.confirm_for_publish(key)
            job = self.ledger.get(key)
        if job['state'] == 'draft':
            raise DraftBlocked(job)
        if job['state'] != 'prepared':
            if job['state'] in ('submitting', 'publication_uncertain'):
                raise UploadBlocked('Uncertain submission requires reconciliation before publication')
            raise UploadBlocked('Only prepared jobs can be published (current state: ' + job['state'] + ')')
        # Revalidate live source; Cleaner holds it while this job is active.
        log_event('stage', job, stage='check_source')
        source = Path(job['source_artifact']).read_bytes()
        import asyncio
        live, files = await asyncio.to_thread(
            lambda: (client.inventory(job['source_hash']), client.files(job['source_hash'])))
        if client.name != job['source_node'] or live.get('save_path') != job['save_path']:
            raise UploadBlocked('Source client or save path changed; prepare a new job')
        verify_completed(source, live, files)
        await asyncio.to_thread(check_reuse_space, client)
        log_event('stage', job, stage='load_form')
        form = await adapter.load_form(job)
        job, variant = await self.variant(job, source, form, client)
        if _extract_torrent_info_hash(variant) != job['prepared_hash']:
            raise UploadBlocked('Prepared variant no longer matches the rule')
        log_event('stage', job, stage='record_preflight')
        self.ledger.record_check(key, job, {'status': 'unknown', 'complete': False, 'reason': 'check_in_progress'})
        log_event('stage', job, stage='duplicate_check')
        # Skip duplicate check if already confirmed clear in job (operator-verified absence)
        existing_check = job.get('duplicate_check') or {}
        if existing_check.get('status') == 'clear' and existing_check.get('complete') is True:
            evidence = existing_check
        else:
            evidence = await adapter.check_duplicates(job)
        if (job['target_site'] in ('DEDBIT', 'BITSUSE')
                and evidence.get('status') == 'duplicate' and evidence.get('complete') is True
                and 'ownership' not in evidence):
            from upload_ownership import inspect_ownership
            evidence = {**evidence, 'ownership': await inspect_ownership(adapter, evidence['listing'])}
        if isinstance(evidence, dict):
            log_event('duplicate_result', job, status=evidence.get('status'), complete=evidence.get('complete'),
                      pages=evidence.get('pages'), candidates_checked=evidence.get('candidates_checked'), reason=evidence.get('reason'))
        if evidence.get('status') != 'clear' or evidence.get('complete') is not True:
            self.ledger.record_check(key, job, evidence)
            from upload_ownership import confirmed_other_duplicate
            if confirmed_other_duplicate(evidence):
                result = self.ledger.cancel_other_duplicate(key, self.ledger.get(key))
                log_event('state_change', result, reason='duplicate_existing_other_uploader')
                return result
            raise UploadBlocked(duplicate_block_reason(evidence, job['target_site']))
        # Duplicate search navigates away: refresh nonce and validate fields once more.
        log_event('stage', job, stage='load_form')
        form = await adapter.load_form(job)
        job, variant = await self.variant(job, source, form, client)
        path = write_artifact(self.ledger.artifacts, key, 'submission', variant, upload_filename(job))
        log_event('stage', job, stage='fill_form', metainfo_bytes=len(variant))
        await adapter.fill(job, path)
        await asyncio.to_thread(check_reuse_space, client)
        self.ledger.claim_submission(key, job, evidence)
        log_event('state_change', job, state='submitting', stage='submit_form')
        try:
            listing = await adapter.submit(job)
            self.ledger.record_publication(key, listing)
            log_event('state_change', job, state='published', listing_id=listing.get('torrent_id'))
        except UploadRejected as exc:
            log_event('job_error', job, stage='submit_form', reason=exc.code, error_type=type(exc).__name__)
            self.ledger.transition(key, {'submitting'}, 'prepared',
                last_submission_failure={'code': exc.code, 'title_limit': exc.title_limit, 'verified_at': stamp()})
            raise
        except BaseException as exc:
            failure = publication_failure(adapter, exc)
            log_event('job_error', job, state='publication_uncertain',
                      stage=failure['stage'], error_type=type(exc).__name__,
                      failure_detail=failure.get('failure_detail'))
            self.ledger.transition(key, {'submitting'}, 'publication_uncertain',
                                   last_publication_failure=failure)
            raise
        return await self.verify_publication(key, adapter)

    async def verify_publication(self, key, adapter):
        job = self.ledger.get(key)
        try:
            log_event('stage', job, stage='download_canonical')
            canonical = await adapter.download_listing(job['listing']['details_url'])
            result = self.ledger.accept_canonical(key, canonical)
            log_event('state_change', result, stage='canonical_verified', metainfo_bytes=len(canonical),
                      target_hash=result.get('target_hash'))
            return result
        except Exception as exc:
            log_event('job_error', job, stage='verify_canonical', error_type=type(exc).__name__)
            self.ledger.transition(key, {'published', 'verification_failed'}, 'verification_failed')
            raise

    def _seed_artifacts(self, job, client):
        if job['source_node'] != client.name:
            raise UploadBlocked('Cross-seed must use the verified source client and save path')
        source = Path(job['source_artifact']).read_bytes()
        live = client.inventory(job['source_hash'])
        if live.get('save_path') != job['save_path']:
            raise UploadBlocked('Source save path changed')
        verify_completed(source, live, client.files(job['source_hash']))
        if payload_signature(source) != job['content_group_id']:
            raise UploadBlocked('Source payload no longer matches the seed job')
        content = Path(job['canonical_artifact']).read_bytes()
        if (_extract_torrent_info_hash(content) != job['target_hash']
                or payload_signature(content) != publication_signature(job)):
            raise UploadBlocked('Canonical artifact changed')
        return content

    def seed(self, key, client, resume=False, *, wait_seconds=0, stopped=lambda: False):
        if type(wait_seconds) is not int or not 0 <= wait_seconds <= 1800:
            raise UploadBlocked('Recheck wait must be an integer from 0 to 1800 seconds')
        job = self.ledger.get(key)
        if stopped(): return job
        if job['source_node'] != client.name:
            raise UploadBlocked('Cross-seed must use the verified source client and save path')
        if job['state'] == 'seed_uncertain':
            job = self.reconcile_seed(key, client, automatic=True, stopped=stopped)
            if wait_seconds == 0 or not resume: return job
        if job['state'] == 'verified':
            log_event('stage', job, stage='check_source_before_seed')
            content = self._seed_artifacts(job, client)
            check_reuse_space(client)
            if stopped(): return self.ledger.get(key)
            if client.inventory(job['target_hash'], missing_ok=True) is not None:
                job = self.reconcile_seed(key, client, automatic=True, stopped=stopped)
            else:
                if stopped(): return self.ledger.get(key)
                # Persist before client mutation: never blindly retry an interrupted add.
                self.ledger.transition(key, {'verified'}, 'adding')
                log_event('state_change', job, state='adding', stage='add_paused')
                try:
                    if not client.add_paused(content, job):
                        raise RuntimeError('Paused add not confirmed')
                    log_event('stage', job, stage='request_recheck', target_hash=job['target_hash'])
                    observed = request_recheck(client, job['target_hash'])
                    self.ledger.transition(key, {'adding'}, 'rechecking', recheck_requested_at=stamp(), recheck_observed=observed)
                    log_event('state_change', job, state='rechecking', target_hash=job['target_hash'])
                    # Observe checking and a completed state before any resume.
                except BaseException as exc:
                    log_event('job_error', job, state='seed_uncertain', stage='add_or_recheck', error_type=type(exc).__name__)
                    self.ledger.transition(key, {'adding'}, 'seed_uncertain')
                    raise
            job = self.ledger.get(key)
            if wait_seconds == 0 or not resume: return job
        if job['state'] != 'rechecking':
            return job
        deadline = time.monotonic() + wait_seconds

        def wait_for_update():
            if not resume or wait_seconds == 0: return False
            if time.monotonic() >= deadline:
                log_event('recheck_wait', job, status='wait_timeout', reason='continue_next_cycle')
                return False
            next_read = min(deadline, time.monotonic() + 5)
            while time.monotonic() < next_read:
                if stopped(): return False
                time.sleep(min(1, max(0, next_read - time.monotonic())))
            return not stopped()

        while True:
            if stopped(): return self.ledger.get(key)
            job = self.ledger.get(key)
            if job['state'] != 'rechecking': return job
            row = client.inventory(job['target_hash'])
            if row.get('save_path') != job['save_path']:
                raise UploadBlocked('Target save path changed during recheck')
            state = str(row.get('state', '')).lower()
            log_event('recheck_wait', job, status=state, progress=row.get('progress'), amount_left=row.get('amount_left'))
            if is_rechecking_state(state):
                if state.startswith('checking') and not job.get('recheck_observed'):
                    job = self.ledger.transition(key, {'rechecking'}, 'rechecking', recheck_observed=True)
            elif job.get('recheck_observed') or client.recheck_complete(job['target_hash']):
                break
            if not wait_for_update(): return self.ledger.get(key)
        verify_completed(Path(job['canonical_artifact']).read_bytes(), row, client.files(job['target_hash']))
        if not resume:
            log_event('job_skip', job, reason='resume_disabled')
            return job
        if stopped(): return self.ledger.get(key)
        check_reuse_space(client)
        log_event('stage', job, stage='resume_seed', target_hash=job['target_hash'])
        if not client.resume(job['target_hash']):
            raise RuntimeError('Resume not confirmed')
        # Starting can be asynchronous. Poll confirmation without sending start again.
        while True:
            if stopped(): return self.ledger.get(key)
            confirmed = client.inventory(job['target_hash'])
            if confirmed.get('save_path') != job['save_path']:
                raise UploadBlocked('Target save path changed after resume')
            verify_completed(Path(job['canonical_artifact']).read_bytes(), confirmed, client.files(job['target_hash']))
            if str(confirmed.get('state', '')).lower() in ('uploading', 'stalledup', 'forcedup'):
                break
            log_event('recheck_wait', job, status='await_seed_confirmation')
            if not wait_for_update(): return self.ledger.get(key)
        def apply(data):
            current = data['upload_jobs'][key]
            if current['state'] != 'rechecking':
                raise UploadBlocked('Seed state changed during verification')
            for record in data['torrents']:
                if infohash(record['client_info'].get('hash')) == job['target_hash']:
                    locations = record.setdefault('node_locations', [])
                    locations[:] = [loc for loc in locations if loc.get('seedbox_host') != client.name]
                    locations.append({'seedbox_host': client.name, 'save_path': confirmed['save_path'],
                        'present': True, 'inventory_verified': True, 'verified_at': stamp(),
                        'verification_method': 'live_upload_recheck_complete'})
            current.update(state='seeding', verified_at=stamp(), updated_at=stamp())
            return deepcopy(current)
        result = self.ledger.store.update(apply)
        log_event('state_change', result, target_hash=job['target_hash'])
        return result

    def reconcile_seed(self, key, client, *, automatic=False, stopped=lambda: False):
        job = self.ledger.get(key)
        if not automatic and job['state'] in ('verified', 'rechecking'):
            raise UploadBlocked('Job is ' + job['state'] + '; use seed ' + job['id']
                                + '. reconcile-seed only recovers adding/seed_uncertain jobs')
        allowed = ('verified', 'seed_uncertain') if automatic else ('adding', 'seed_uncertain')
        if job['state'] not in allowed or client.name != job['source_node']:
            raise UploadBlocked('Only an uncertain add on its source client can be reconciled')
        if stopped(): return job
        log_event('stage', job, stage='reconcile_seed')
        content = self._seed_artifacts(job, client)
        row = client.inventory(job['target_hash'], missing_ok=True)
        if row is None:
            raise UploadBlocked('Target hash is absent; refusing another add for an uncertain seed job')
        if infohash(row.get('hash')) != job['target_hash']:
            raise UploadBlocked('Existing target hash differs from the canonical torrent')
        if row.get('save_path') != job['save_path']:
            raise UploadBlocked('Existing target save path differs from the verified source')
        is_stopped = (str(row.get('state', '')).lower() in ('pausedup', 'pauseddl', 'stoppedup', 'stoppeddl')
                      or row.get('paused') is True
                      or (type(row.get('rt_state')) is int and row['rt_state'] == 0
                          and type(row.get('rt_active')) is int and row['rt_active'] == 0))
        if automatic and not is_stopped:
            raise UploadBlocked('Existing target is not stopped; reconcile it explicitly')
        from torrent_metainfo import _extract_torrent_manifest
        m = _extract_torrent_manifest(content)
        expected = [(m['root_name'] + '/' + f['path'] if m['multi_file'] else f['path'], f['size_bytes']) for f in m['files']]
        ordinary = [(m['root_name'] + '/' + f['path'] if m['multi_file'] else f['path'], f['size_bytes'])
                    for f in m['files'] if not f.get('is_padding')]
        if sorted((f['path'], f['size_bytes']) for f in client.files(job['target_hash'])) not in (sorted(expected), sorted(ordinary)):
            raise UploadBlocked('Existing target manifest differs from canonical torrent')
        if stopped(): return self.ledger.get(key)
        check_reuse_space(client)
        # Claim before rechecking an existing target. Never send another add.
        self.ledger.transition(key, {job['state']}, 'adding',
                               seed_recovery={'method': 'existing_client_torrent', 'checked_at': stamp()})
        try:
            observed = request_recheck(client, job['target_hash'])
            result = self.ledger.transition(key, {'adding'}, 'rechecking',
                                           recheck_requested_at=stamp(), recheck_observed=observed)
        except BaseException:
            self.ledger.transition(key, {'adding'}, 'seed_uncertain')
            raise
        log_event('state_change', result, stage='existing_target_rechecked', target_hash=result['target_hash'])
        return result

    def adopt_active_target(self, key, client):
        """Bind a verified job to a target that is already seeding, without recheck."""
        job = self.ledger.get(key)
        if (job['state'] != 'verified' or not job.get('target_hash')
                or not job.get('canonical_artifact')):
            raise UploadBlocked('Only a verified job with a canonical hash can adopt an active target')
        if client.name != job['source_node']:
            raise UploadBlocked('Cross-seed must use the verified source client')
        content = self._seed_artifacts(job, client)
        target_files = client.files(job['target_hash'])
        row = client.inventory(job['target_hash'], missing_ok=True)
        if row is None:
            raise UploadBlocked('Target hash is absent; use seed to add and recheck it')
        if infohash(row.get('hash')) != job['target_hash']:
            raise UploadBlocked('Existing target hash differs from the canonical torrent')
        if row.get('save_path') != job['save_path']:
            raise UploadBlocked('Existing target save path differs from the verified source')
        state = str(row.get('state', '')).lower()
        if state not in ('uploading', 'stalledup', 'forcedup'):
            raise UploadBlocked('Existing target is not actively seeding; this command never stops or resumes torrents')
        from torrent_metainfo import _extract_torrent_manifest
        manifest = _extract_torrent_manifest(content)
        expected = [(manifest['root_name'] + '/' + f['path'] if manifest['multi_file'] else f['path'], f['size_bytes'])
                    for f in manifest['files']]
        ordinary = [(manifest['root_name'] + '/' + f['path'] if manifest['multi_file'] else f['path'], f['size_bytes'])
                    for f in manifest['files'] if not f.get('is_padding')]
        actual = sorted((f['path'], f['size_bytes']) for f in target_files)
        if actual not in (sorted(expected), sorted(ordinary)):
            raise UploadBlocked('Existing target manifest differs from canonical torrent')
        verify_completed(content, row, target_files)

        def apply(data):
            current = data['upload_jobs'][key]
            if current['state'] != 'verified' or infohash(current.get('target_hash')) != job['target_hash']:
                raise UploadBlocked('Seed state changed during active-target adoption')
            listing = current.get('listing') or {}
            site = job['target_site']; tid = str(listing.get('torrent_id', ''))
            for other_key, other in data['upload_jobs'].items():
                if other_key == key or other.get('state') == 'cancelled':
                    continue
                if (infohash(other.get('target_hash')) == job['target_hash']
                        or (other.get('target_site') == site
                            and str((other.get('listing') or {}).get('torrent_id', '')) == tid)):
                    raise UploadBlocked('Existing target is already linked to another upload job')
            group = data['content_groups'][job['content_group_id']]
            if job['target_hash'] not in group['hashes']:
                raise UploadBlocked('Canonical hash is not linked to this content group')
            record = data['site_records'].get(site + ':' + tid)
            if record and infohash(record.get('infohash')) not in (None, job['target_hash']):
                raise UploadBlocked('Listing is mapped to another hash')
            rows = [r for r in data['torrents'] if infohash(r.get('client_info', {}).get('hash')) == job['target_hash']]
            if not rows:
                raise UploadBlocked('Canonical torrent row is missing; verify the listing first')
            target_row = rows[0]
            if target_row.get('content_group_id') not in (None, job['content_group_id']):
                raise UploadBlocked('Canonical torrent row belongs to another content group')
            target_row['content_group_id'] = job['content_group_id']
            for entry in target_row.get('site_listings', []):
                if (str(entry.get('site_key') or '').upper() == site.upper()
                        and str(entry.get('torrent_id', '')) == tid):
                    entry['verified'] = True
                    entry['infohash'] = job['target_hash']
            checked = stamp()
            locations = target_row.setdefault('node_locations', [])
            location = next((loc for loc in locations if loc.get('seedbox_host') == client.name), None)
            if location is None:
                location = {'seedbox_host': client.name, 'save_path': row['save_path']}
                locations.append(location)
            location.update(present=True, inventory_verified=True, active_seed_verified=True,
                            verified_at=checked, verification_method='live_active_target_no_recheck',
                            save_path=row['save_path'])
            current.update(state='seeding', verified_at=checked, updated_at=checked,
                seed_recovery={'method': 'existing_active_target', 'checked_at': checked,
                               'target_hash': job['target_hash'], 'listing': deepcopy(listing),
                               'client_state': state})
            return deepcopy(current)
        result = self.ledger.store.update(apply)
        log_event('state_change', result, stage='active_target_adopted', target_hash=job['target_hash'])
        return result
