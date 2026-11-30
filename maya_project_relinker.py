# -*- coding: utf-8 -*-
"""Maya Project Relinker (MPR) — preview release v0.1.0.

Relink Maya projects moved between macOS /Volumes/<drive> and Windows
drive letters (or between drive letters), including the same external disk.
Repair references, supported texture paths and native Alembic paths. Disk edits are limited to Maya ASCII
(.ma); live operations never save the scene automatically. Always work on
an independent project copy. See README.md for installation and limitations.
"""

import datetime
import glob
import hashlib
import os
import re
import shutil
import tempfile

try:
    import maya.cmds as cmds
except ImportError:
    cmds = None

__version__ = '0.1.0'
WINDOW_NAME = 'MPR_ProjectRelinkerWindow'
UI = {}

# The actual Maya file reference commands may span several lines. Restrict
# replacements to the final quoted file path in a `file -r/-rdi ...;` command.
FILE_BEGIN = re.compile(rb'file[ \t\r\n]+')
REF_FLAG = re.compile(rb'(?<!\S)-(?:rdi|r|reference|referenceDepthInfo)(?=[ \t\r\n])')
QUOTED = re.compile(rb'"((?:\\.|[^"\\])*)"', re.S)


def norm_text(path):
    """Normalize separators, including escaped Windows separators in ASCII tokens."""
    value = path.replace('\\', '/')
    prefix = '//' if value.startswith('//') else ('/' if value.startswith('/') else '')
    return prefix + re.sub(r'/+', '/', value.lstrip('/'))


def clean_root(s):
    value = norm_text((s or '').strip().strip('"').strip("'"))
    return value.rstrip('/')


def is_absolute(path):
    return path.startswith('/') or bool(re.match(r'^[A-Za-z]:/', path))


def windows_style(path):
    return path.startswith('//') or bool(re.match(r'^[A-Za-z]:/', path))


def path_key(path):
    path = norm_text(path)
    return path.casefold() if windows_style(path) else path


def validate_roots(old, new):
    for root in (old, new):
        if (not is_absolute(root) or root in ('/', '//') or
                re.fullmatch(r'[A-Za-z]:/?', root) or
                (root.startswith('//') and len(root[2:].split('/')) < 2) or
                any(x in ('.', '..') for x in root.split('/')) or
                any(x in root for x in ('"', '\n', '\r', '\x00'))):
            raise ValueError('Use two absolute project folder paths, not a drive/filesystem root.')
    if is_under_root(old, new) or is_under_root(new, old):
        raise ValueError('Source and destination must be distinct, non-overlapping roots.')
    if not os.path.isdir(new):
        raise ValueError('Destination project folder does not exist: ' + new)
    if os.path.isdir(old):
        if os.path.samefile(old, new):
            raise ValueError('Source and destination are the same folder.')
        source_real, dest_real = map(os.path.realpath, (old, new))
        if is_under_root(source_real, dest_real) or is_under_root(dest_real, source_real):
            raise ValueError('Source and destination resolve to overlapping folders.')
    return old, new


def is_maya_ascii(raw):
    return raw.lstrip(b'\xef\xbb\xbf').startswith(b'//Maya ASCII ')


def norm_bytes(path):
    return norm_text(path.decode('utf-8')).encode('utf-8')


def is_under_root(path, root):
    path, root = norm_text(path), norm_text(root).rstrip('/')
    if windows_style(root):
        path, root = path.casefold(), root.casefold()
    return path == root or path.startswith(root + '/')


def remap(path_bytes, oldroot, newroot):
    """Map only absolute paths under the source root, without traversal."""
    try:
        path = norm_text(path_bytes.decode('utf-8'))
    except UnicodeDecodeError:
        return None
    old, new = clean_root(oldroot), clean_root(newroot)
    if not old or not new or not is_absolute(path) or not is_under_root(path, old):
        return None
    if any(part in ('.', '..') for part in path.split('/')):
        return None
    suffix = path.split('/')[len(old.split('/')):]
    target = new + ('/' + '/'.join(suffix) if suffix else '')
    if any(c in target for c in ('"', '\n', '\r', '\x00')):
        return None
    return target.encode('utf-8')


# Tokenize only structural boundaries; quoted strings and comments are consumed
# as units so embedded MEL text cannot be mistaken for scene commands.
_COMMAND_PART = re.compile(rb'//[^\r\n]*|/\*[\s\S]*?\*/|"(?:\\.|[^"\\])*"|;|[^/";]+|/', re.S)


def command_spans(raw):
    start = None
    for token in _COMMAND_PART.finditer(raw):
        value = token.group()
        if value.startswith((b'//', b'/*')):
            continue
        if value == b';':
            if start is not None:
                yield start, token.end()
            start = None
        elif start is None and value.strip():
            start = token.start() + len(value) - len(value.lstrip())


def maya_file_commands(raw):
    yield from ascii_commands(raw, FILE_BEGIN)


def reference_tokens(raw):
    """(start_byte,end_byte,original_byte_path) for Maya reference filenames."""
    for position, command in maya_file_commands(raw):
        if not REF_FLAG.search(QUOTED.sub(b'""', command)):
            continue
        quoted = list(QUOTED.finditer(command))
        if not quoted:
            continue
        last = quoted[-1]
        value = last.group(1)
        v = norm_bytes(value).lower()
        if v.endswith(b'.ma') or v.endswith(b'.mb'):
            yield position + last.start(1), position + last.end(1), value


# ---------------------------------------------------------------------------
# Texture path support: Maya file / Arnold aiImage / imagePlane.
# We only change the final quoted value of a string setAttr command.
# The scan does not search-and-replace arbitrary text in an ASCII Maya file.
# ---------------------------------------------------------------------------
SET_ATTR_BEGIN = re.compile(rb'(?m)^[ \t]*setAttr[ \t]+')
CREATE_NODE_BEGIN = re.compile(rb'(?m)^[ \t]*createNode[ \t]+')
STRING_TYPE = re.compile(rb'(?<!\S)-type[ \t]+"string"|(?<!\S)-typ[ \t]+"string"')
CREATE_NODE_TYPE = re.compile(rb'^[ \t]*createNode[ \t]+([^ \t\r\n;]+)')


def ascii_commands(raw, begin_pattern):
    """Yield complete commands beginning with the requested command type."""
    for start, end in command_spans(raw):
        if begin_pattern.match(raw, start):
            yield start, raw[start:end]


def texture_tokens(raw):
    """Yield (byte_start, byte_end, saved_path, texture_kind).

    Recognizes string setAttr paths in a Maya ASCII node block; supports
    multiline commands. Does not edit reference-override statements.
    """
    begins = re.compile(rb'(?:createNode|select|setAttr)[ \t\r\n]+')
    node_type = ''
    for offset, cmd in ascii_commands(raw, begins):
        lead = cmd.lstrip()
        if lead.startswith(b'createNode'):
            m = CREATE_NODE_TYPE.match(cmd)
            node_type = m.group(1).decode('ascii', 'replace') if m else ''
            continue
        if lead.startswith(b'select'):
            node_type = ''
            continue
        if not STRING_TYPE.search(cmd):
            continue
        quotes = list(QUOTED.finditer(cmd))
        if len(quotes) < 3:
            continue
        attr = quotes[0].group(1).decode('utf-8', 'replace').lower()
        if not attr.startswith('.') or attr.count('.') != 1:
            continue
        suffix = attr[1:]
        kind = None
        if suffix in ('ftn', 'filetexturename') and node_type.lower() == 'file':
            kind = 'file'
        elif suffix in ('filename', 'fn') and node_type.lower() == 'aiimage':
            kind = 'aiImage'
        elif suffix in ('imagename', 'imn') and node_type.lower() == 'imageplane':
            kind = 'imagePlane'
        if kind is None:
            continue
        last = quotes[-1]
        val = last.group(1)
        if not val or b'\x00' in val:
            continue
        yield offset + last.start(1), offset + last.end(1), val, kind


def texture_target_exists(path):
    """Exact paths + conservative UDIM/UVTILE/sequence wildcard checks."""
    if os.path.isfile(path):
        return True, 'EXACT FILE'
    replacements = [
        ('<udim>', '[0-9][0-9][0-9][0-9]'),
        ('<uvtile>', 'u[0-9]*_v[0-9]*'),
        ('<f>', '[0-9]*'),
        ('%(udim)d', '[0-9][0-9][0-9][0-9]'),
    ]
    pattern = path
    for token, wildcard in replacements:
        pattern = re.sub(re.escape(token), lambda _: wildcard, pattern, flags=re.I)
    pattern = re.sub(r'#{2,}', lambda m: '[0-9]' * len(m.group(0)), pattern)
    if pattern == path:
        return False, 'FILE NOT FOUND'
    # glob wildcard needs to remain in the basename, not in directories.
    directory = os.path.dirname(pattern)
    if not os.path.isdir(directory):
        return False, 'TEXTURE DIRECTORY NOT FOUND'
    try:
        for f in glob.iglob(pattern):
            if os.path.isfile(f):
                return True, 'PATTERN MATCH EXISTS (not all tiles/frames checked)'
    except OSError:
        pass
    return False, 'NO UDIM/TILE/FRAME MATCH'


def scan_texture_one(path, oldroot, newroot):
    raw = read_bytes(path)
    result = {
        'path': path,
        'sha': hashlib.sha256(raw).hexdigest(),
        'valid': is_maya_ascii(raw[:512]),
        'entries': [],
        'edits': []
    }
    if not result['valid']:
        return result
    for start, end, token, kind in texture_tokens(raw):
        current = norm_bytes(token).decode('utf-8', 'replace')
        mapped = remap(token, oldroot, newroot)
        if mapped is not None:
            target = mapped.decode('utf-8', 'replace')
            ok, description = texture_target_exists(target)
            if ok and mapped != token:
                result['edits'].append((start, end, mapped))
            state = 'READY' if ok else 'MISSING TEXTURE (' + description + ')'
            if ok and description.startswith('PATTERN'):
                state = 'READY (pattern, check tile set)'
        else:
            target = None
            if is_under_root(current, newroot):
                ok, description = texture_target_exists(current)
                state = 'ALREADY LOCAL' if ok else 'LOCAL TEXTURE MISSING'
            else:
                state = 'OTHER/RELATIVE TEXTURE PATH - not mapped'
        result['entries'].append((state, kind, current, target))
    return result


def scan_project_textures(oldroot, newroot):
    oldroot, newroot = validate_roots(clean_root(oldroot), clean_root(newroot))
    if not os.path.isdir(newroot):
        raise RuntimeError('Current project root not found: ' + newroot)
    result = {'old': oldroot, 'new': newroot, 'records': [],
              'invalid': [], 'unreadable': [], 'metadata': 0, 'scanned': 0}
    for directory, dirnames, filenames in os.walk(newroot, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames
                             if d.lower() not in ('__pycache__', '__macosx', '.git')
                             and not os.path.islink(os.path.join(directory, d)))
        for filename in sorted(filenames):
            if filename.startswith('._'):
                result['metadata'] += 1
                continue
            if not filename.lower().endswith('.ma'):
                continue
            fullpath = os.path.join(directory, filename)
            result['scanned'] += 1
            if os.path.islink(fullpath):
                result['unreadable'].append(fullpath + ' (symbolic link skipped)')
                continue
            try:
                rec = scan_texture_one(fullpath, oldroot, newroot)
                if rec['valid']:
                    result['records'].append(rec)
                else:
                    result['invalid'].append(fullpath)
            except (OSError, ValueError) as err:
                result['unreadable'].append('%s: %s' % (fullpath, err))
    return result


def texture_plan_text(plan):
    change = [r for r in plan['records'] if r['edits']]
    lines = ['TEXTURE PREVIEW - NO CHANGES',
             'Source root: ' + plan['old'],
             'Destination root: ' + plan['new'],
             'Scanned .ma files: %d' % plan['scanned'],
             'Editable texture paths: %d in %d files' %
             (sum(len(r['edits']) for r in change), len(change)),
             'Skipped invalid .ma files: %d; macOS ._ files: %d' %
             (len(plan['invalid']), plan['metadata']), '']
    for rec in plan['records']:
        if not rec['entries']:
            continue
        display = [entry for entry in rec['entries'] if entry[0] not in ('ALREADY LOCAL',)]
        if not display:
            continue
        lines.append('FILE: ' + os.path.relpath(rec['path'], plan['new']))
        for state, kind, current, target in display:
            lines.append('  [%s - %s] %s' % (state, kind, current))
            if target:
                lines.append('      -> ' + target)
    if plan['invalid']:
        lines.append('\nINVALID .ma SOURCES (skipped):')
        lines.extend('  ' + os.path.relpath(x, plan['new']) for x in plan['invalid'])
    if plan['unreadable']:
        lines.append('\nUNREADABLE .ma SOURCES (skipped):')
        lines.extend('  ' + x for x in plan['unreadable'])
    lines.extend(['', 'Only supported texture path attributes in valid .ma are edited.',
                  'Existing textures are NEVER copied or renamed.',
                  'Referenced .mb interiors and unknown plugin nodes are not handled.'])
    return '\n'.join(lines)


def read_bytes(path):
    with open(path, 'rb') as f:
        return f.read()


def valid_target(path):
    if not os.path.isfile(path):
        return False, 'MISSING TARGET'
    if path.lower().endswith('.ma'):
        try:
            if not is_maya_ascii(read_bytes(path)[:512]):
                return False, 'INVALID TARGET HEADER'
        except OSError:
            return False, 'UNREADABLE TARGET'
    return True, 'FOUND'


def scan_one(path, oldroot, newroot):
    raw = read_bytes(path)
    result = {
        'path': path,
        'sha': hashlib.sha256(raw).hexdigest(),
        'valid': is_maya_ascii(raw[:512]),
        'entries': [],
        'edits': []
    }
    if not result['valid']:
        return result
    for start, end, value in reference_tokens(raw):
        current = norm_bytes(value).decode('utf-8', 'replace')
        replacement = remap(value, oldroot, newroot)
        if replacement is not None:
            target = replacement.decode('utf-8', 'replace')
            ok, state = valid_target(target)
            state = 'READY' if ok else state
            if ok and replacement != value:
                result['edits'].append((start, end, replacement))
        else:
            target = None
            if is_under_root(current, newroot):
                ok, _ = valid_target(current)
                state = 'ALREADY LOCAL' if ok else 'LOCAL TARGET MISSING/INVALID'
            elif is_absolute(current):
                ok, _ = valid_target(current)
                state = 'OTHER ROOT EXISTS' if ok else 'OTHER ROOT MISSING'
            else:
                state = 'RELATIVE / NOT REMAPPED'
        result['entries'].append((state, current, target))
    return result


def scan_project(oldroot, newroot):
    oldroot, newroot = validate_roots(clean_root(oldroot), clean_root(newroot))
    if not os.path.isdir(newroot):
        raise RuntimeError('Destination project root not found: ' + newroot)
    result = {'old': oldroot, 'new': newroot, 'records': [],
              'invalid': [], 'unreadable': [], 'metadata': 0, 'scanned': 0}
    for directory, dirnames, filenames in os.walk(newroot, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames
                             if d.lower() not in ('__pycache__', '__macosx', '.git')
                             and not os.path.islink(os.path.join(directory, d)))
        for filename in sorted(filenames):
            if filename.startswith('._'):
                result['metadata'] += 1
                continue
            if not filename.lower().endswith('.ma'):
                continue
            fullpath = os.path.join(directory, filename)
            result['scanned'] += 1
            if os.path.islink(fullpath):
                result['unreadable'].append(fullpath + ' (symbolic link skipped)')
                continue
            try:
                record = scan_one(fullpath, oldroot, newroot)
                if not record['valid']:
                    result['invalid'].append(fullpath)
                else:
                    result['records'].append(record)
            except (OSError, ValueError) as err:
                result['unreadable'].append('%s: %s' % (fullpath, err))
    return result


def plan_text(plan, verbose=True):
    changed = [r for r in plan['records'] if r['edits']]
    count = sum(len(r['edits']) for r in changed)
    missed = [(r['path'], ent) for r in plan['records'] for ent in r['entries']
              if ent[0] in ('MISSING TARGET', 'INVALID TARGET HEADER',
                            'UNREADABLE TARGET', 'LOCAL TARGET MISSING/INVALID',
                            'OTHER ROOT MISSING')]
    lines = [
        'PREVIEW - NO FILES CHANGED',
        'SOURCE ROOT: ' + plan['old'],
        'DESTINATION ROOT: ' + plan['new'],
        'Scanned .ma files: %d' % plan['scanned'],
        'READY: %d path occurrences in %d .ma files' % (count, len(changed)),
        'Missing/invalid/unmapped absolute references: %d' % len(missed),
        'Ignored macOS ._ metadata files: %d' % plan['metadata'],
        'Skipped invalid .ma headers: %d' % len(plan['invalid']),
        'Unreadable files: %d' % len(plan['unreadable']),
        ''
    ]
    if verbose:
        for rec in changed:
            lines.append('FILE: ' + os.path.relpath(rec['path'], plan['new']))
            for state, current, target in rec['entries']:
                if state == 'READY':
                    lines.append('  [READY] %s' % current)
                    lines.append('       -> %s' % target)
        lines.append('')
    if missed:
        lines.append('UNRESOLVED (NOT REPLACED):')
        for source, (state, current, target) in missed:
            lines.append('  [%s] %s : %s' % (state, os.path.relpath(source, plan['new']), current))
            if target:
                lines.append('       -> ' + target)
    if plan['invalid']:
        lines.append('INVALID .ma HEADERS (SKIPPED; inspect separately if needed):')
        lines.extend('  ' + x for x in plan['invalid'])
    if plan['unreadable']:
        lines.append('UNREADABLE .ma FILES (SKIPPED):')
        lines.extend('  ' + x for x in plan['unreadable'])
    lines.extend(['', 'Only reference file path tokens in valid .ma files are edited.',
                  '.mb files are NOT edited on disk. No automatic loading/saving.'])
    return '\n'.join(lines)


def patch_one(record):
    """Hash-check, backup, stage, verify and replace one Maya ASCII file."""
    path = record['path']
    if os.path.islink(path) or os.stat(path).st_nlink > 1:
        raise RuntimeError('Refusing symlink or hardlinked scene: ' + path)
    original = read_bytes(path)
    if hashlib.sha256(original).hexdigest() != record['sha']:
        raise RuntimeError('Changed since scan; not touching: ' + path)
    if not is_maya_ascii(original[:512]):
        raise RuntimeError('Invalid Maya ASCII header: ' + path)
    patched = original
    boundary = len(original)
    for start, end, value in sorted(record['edits'], key=lambda x: x[0], reverse=True):
        if not 0 <= start < end <= boundary or original[start:end] == value:
            raise RuntimeError('Unexpected path token; refusing: ' + path)
        patched = patched[:start] + value + patched[end:]
        boundary = start
    if not is_maya_ascii(patched[:512]):
        raise RuntimeError('Bad result header; refusing: ' + path)
    stamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    backup = path + '.MPR_ORIGINAL_' + stamp + '.bak'
    shutil.copy2(path, backup)
    if hashlib.sha256(read_bytes(backup)).hexdigest() != record['sha']:
        raise RuntimeError('Backup verification failed: ' + backup)
    temp = None
    try:
        fd, temp = tempfile.mkstemp(prefix='.MPR_PATCH_', suffix='.tmp',
                                    dir=os.path.dirname(path))
        with os.fdopen(fd, 'wb') as f:
            f.write(patched)
            f.flush()
            os.fsync(f.fileno())
        shutil.copymode(path, temp)
        if read_bytes(temp) != patched:
            raise RuntimeError('Temporary result verification failed: ' + path)
        if os.path.islink(path) or hashlib.sha256(read_bytes(path)).hexdigest() != record['sha']:
            raise RuntimeError('Scene changed during repair; refusing: ' + path)
        os.replace(temp, path)
        temp = None
    finally:
        if temp and os.path.exists(temp):
            os.remove(temp)
    return backup


def validate_nested(startpath, oldroot, newroot):
    """Read-only check of a top-level .ma and reachable nested .ma files.

    This does not ask Maya to open any file, and does not inspect .mb interiors.
    Returns (blockers, warnings).
    """
    blockers, warnings, visited, pending = [], [], set(), [norm_text(startpath)]
    while pending:
        path = pending.pop()
        key = path_key(path)
        if key in visited:
            continue
        visited.add(key)
        ok, state = valid_target(path)
        if not ok:
            blockers.append('%s: %s' % (state, path))
            continue
        if path.lower().endswith('.mb'):
            warnings.append('Binary .mb contents not inspectable: ' + path)
            continue
        try:
            raw = read_bytes(path)
            for _, _, token in reference_tokens(raw):
                child = norm_bytes(token).decode('utf-8', 'replace')
                mapped = remap(token, oldroot, newroot)
                if mapped is not None:
                    blockers.append('OLD SOURCE PATH still inside %s -> %s' % (path, child))
                    continue
                if is_under_root(child, newroot) or is_absolute(child):
                    pending.append(child)
                else:
                    # Relative paths depend on the Maya project workspace.
                    warnings.append('Relative ref (check workspace): %s in %s' % (child, path))
        except Exception as exc:
            blockers.append('Cannot read nested refs in %s (%s)' % (path, exc))
    return blockers, warnings


# ---------------------------------------------------------------------------
# Maya GUI / reference operations: these only execute inside Maya.
# ---------------------------------------------------------------------------
def log(message):
    message = str(message)
    print('\n' + message + '\n')
    if cmds is not None and 'log' in UI:
        try:
            if cmds.scrollField(UI['log'], exists=True):
                cmds.scrollField(UI['log'], edit=True, text=message)
        except Exception:
            pass


def roots():
    old = clean_root(cmds.textFieldButtonGrp(UI['old'], query=True, text=True))
    new = clean_root(cmds.textFieldButtonGrp(UI['new'], query=True, text=True))
    return validate_roots(old, new)


def scene_reference_nodes():
    return [x for x in (cmds.ls(type='reference') or []) if x != 'sharedReferenceNode']


def safe_for_disk_edit():
    # Requiring Maya's `modified=False` caused a false STOP in v2 on some
    # freshly created untitled scenes (settings/scripts can mark them modified).
    # The relevant safety rule is: no named scene and no reference nodes.
    return not cmds.file(query=True, sceneName=True) and not scene_reference_nodes()


def preview(*_):
    try:
        log(plan_text(scan_project(*roots())))
    except Exception as err:
        log('PREVIEW ERROR: ' + str(err))


def repair_on_disk(*_):
    try:
        if not safe_for_disk_edit():
            log('STOP: Disk repair needs an UNTITLED Maya scene with NO references.\n'
                'First save your shot if necessary, then File > New Scene.\n'
                'The script will not discard or overwrite your open shot.')
            return
        plan = scan_project(*roots())
        selected = [r for r in plan['records'] if r['edits']]
        if not selected:
            log('No fixable source reference paths left in valid .ma files.\n\n' + plan_text(plan, False))
            return
        count = sum(len(r['edits']) for r in selected)
        answer = cmds.confirmDialog(
            title='Repair copied project (.ma only)',
            message=('Edit %d .ma files (%d reference paths) across the current project folder?\n'
                     'Invalid Maya ASCII files and ._ metadata files are SKIPPED.\n'
                     'Every changed file gets its own original backup.\n'
                     'No scenes will load or save.\n\n'
                     'Keep an independent backup of your project before continuing. Proceed?' %
                     (len(selected), count)),
            button=['REPAIR', 'Cancel'], defaultButton='Cancel',
            cancelButton='Cancel', dismissString='Cancel')
        if answer != 'REPAIR':
            log('Canceled. No files changed.')
            return
        lines = ['DISK REPAIR RESULTS:']
        for record in selected:
            try:
                backup = patch_one(record)
                lines.append('REPAIRED: %s (%d occurrences)' %
                             (os.path.relpath(record['path'], plan['new']), len(record['edits'])))
                lines.append('  Backup: ' + backup)
            except Exception as err:
                lines.append('STOPPED: %s' % err)
                lines.append('Already repaired files have their individual backups. Do NOT rerun blindly.')
                log('\n'.join(lines))
                return
        after = scan_project(*roots())
        remaining = sum(len(r['edits']) for r in after['records'])
        lines.extend(['', 'Remaining READY occurrences: %d' % remaining,
                      'Skipped %d invalid .ma files and %d ._ metadata files.' %
                      (len(after['invalid']), after['metadata']),
                      'NEXT: Open shot with references OFF, inspect, repath, then LOAD ONE.'])
        log('\n'.join(lines))
    except Exception as err:
        log('DISK REPAIR ERROR: ' + str(err))


# ---------------------------------------------------------------------------
# Texture stages - disk files FIRST, then in-memory loaded Maya texture nodes.
# ---------------------------------------------------------------------------

def preview_disk_textures(*_):
    try:
        log(texture_plan_text(scan_project_textures(*roots())))
    except Exception as err:
        log('TEXTURE DISK PREVIEW ERROR: ' + str(err))


def repair_disk_textures(*_):
    try:
        if not safe_for_disk_edit():
            log('STOP: Texture disk repair requires an UNTITLED Maya scene'
                ' with NO references. Save your shot, then File > New Scene.')
            return
        plan = scan_project_textures(*roots())
        changes = [r for r in plan['records'] if r['edits']]
        if not changes:
            log('No fixable texture paths in supported Maya ASCII nodes.\n'
                + texture_plan_text(plan))
            return
        count = sum(len(r['edits']) for r in changes)
        answer = cmds.confirmDialog(
            title='Repair texture paths in copied .ma files',
            message=('Modify %d copied .ma files (%d texture paths)?\n'
                     'Each modified file gets a verified backup.\n'
                     'No files will load. Nothing in Maya will be saved.\n'
                     'Use a working copy or keep an independent backup. Proceed?' %
                     (len(changes), count)),
            button=['REPAIR TEXTURES', 'Cancel'], defaultButton='Cancel',
            cancelButton='Cancel', dismissString='Cancel')
        if answer != 'REPAIR TEXTURES':
            log('Canceled; no changes.')
            return
        lines = ['TEXTURE DISK REPAIR RESULTS:']
        for rec in changes:
            try:
                backup = patch_one(rec)
                lines.append('REPAIRED %s (%d texture paths)' %
                             (os.path.relpath(rec['path'], plan['new']), len(rec['edits'])))
                lines.append('  Backup: ' + backup)
            except Exception as err:
                lines.append('STOPPED: ' + str(err))
                lines.append('Previously changed files have individual backups.')
                log('\n'.join(lines))
                return
        after = scan_project_textures(*roots())
        remaining = sum(len(r['edits']) for r in after['records'])
        lines.extend(['Remaining ready-to-repair: %d' % remaining,
                      'Next: open shot with references OFF and load rigs.',
                      'Texture nodes stored in .mb or unsupported plugins need separate repair.'])
        log('\n'.join(lines))
    except Exception as err:
        log('TEXTURE DISK REPAIR ERROR: ' + str(err))


TEXTURE_NODE_PLUGS = (
    ('file', 'fileTextureName'),
    ('aiImage', 'filename'),
    ('imagePlane', 'imageName'),
)


def texture_node_entries():
    """Get actual file paths, not Maya file nodes that are not yet loaded."""
    result = []
    for nodetype, attrname in TEXTURE_NODE_PLUGS:
        try:
            nodes = cmds.ls(type=nodetype) or []
        except Exception:
            nodes = []  # Plugin not installed, e.g. Arnold aiImage
        for node in nodes:
            plug = '%s.%s' % (node, attrname)
            try:
                if not cmds.objExists(plug):
                    continue
                raw_path = cmds.getAttr(plug) or ''
                if not isinstance(raw_path, str) or not raw_path.strip():
                    continue
                referenced = bool(cmds.referenceQuery(node, isNodeReferenced=True))
                locked = bool(cmds.getAttr(plug, lock=True))
                result.append((plug, norm_text(raw_path), referenced, locked))
            except Exception as err:
                result.append((plug, '<QUERY ERROR: %s>' % err, True, True))
    return result


def live_texture_plan():
    old, new = roots()
    results = []
    for plug, current, referenced, locked in texture_node_entries():
        newbytes = remap(current.encode('utf-8'), old, new)
        replacement = (newbytes.decode('utf-8', 'replace')
                       if newbytes is not None else None)
        if replacement is not None:
            ok, note = texture_target_exists(replacement)
            status = 'READY' if ok else 'MISSING (' + note + ')'
        elif is_under_root(current, new):
            ok, note = texture_target_exists(current)
            status = 'LOCAL FOUND' if ok else 'LOCAL MISSING (' + note + ')'
        else:
            status = 'OTHER ROOT / RELATIVE (not mapped)'
        results.append({'plug': plug, 'current': current, 'new': replacement,
                        'status': status, 'referenced': referenced,
                        'locked': locked})
    return results


def texture_live_report(items):
    lines = ['CURRENT SCENE TEXTURE PATHS (file, aiImage, imagePlane):',
             'Scene: ' + (cmds.file(query=True, sceneName=True) or '<untitled>'),
             'Found texture nodes: %d' % len(items),
             'READY to repath: %d' % sum(x['status'] == 'READY' for x in items),
             'Referenced nodes: %d (skipped by default)' %
             sum(x['referenced'] for x in items), '']
    if not items:
        lines.append('No texture nodes found. Load the relevant rigs/models first.')
    for item in items:
        lines.append('%s [%s%s%s]' %
                     (item['plug'], item['status'],
                      ', referenced' if item['referenced'] else '',
                      ', locked' if item['locked'] else ''))
        lines.append('  ' + item['current'])
        if item['new']:
            lines.append('   -> ' + item['new'])
    return '\n'.join(lines)


def preview_scene_textures(*_):
    try:
        # Refresh the native Maya File Path Editor's cached list too.
        try:
            cmds.filePathEditor(refresh=True)
        except Exception:
            pass
        log(texture_live_report(live_texture_plan()))
    except Exception as err:
        log('SCENE TEXTURE INSPECTION ERROR: ' + str(err))


def repath_scene_textures(*_):
    try:
        items = live_texture_plan()
        include_ref = bool(cmds.checkBox(UI['texture_ref_overrides'],
                                         query=True, value=True))
        ready = [x for x in items if x['status'] == 'READY' and not x['locked']
                 and (include_ref or not x['referenced'])]
        skipped_ref = [x for x in items if x['status'] == 'READY' and x['referenced']
                       and not include_ref]
        if not ready:
            log('No writable texture nodes to repath.\n'
                'Referenced textures skipped: %d.\n'
                'For referenced model textures, prefer Stage A texture disk repair '
                'then reload the reference.\n\n%s' %
                (len(skipped_ref), texture_live_report(items)))
            return
        choice = cmds.confirmDialog(
            title='Repath current Maya texture nodes (in memory only)',
            message=('Update %d texture plug(s) in the CURRENT scene?\n'
                     '%d referenced texture(s) will be skipped.\n'
                     '%s\n'
                     'No scene is saved automatically. Save As after inspection.' %
                     (len(ready), len(skipped_ref),
                      ('WARNING: Referenced attributes will receive SHOT reference edits.'
                       if include_ref else 'Referenced attributes are protected.'))),
            button=['REPATH TEXTURES', 'Cancel'], defaultButton='Cancel',
            cancelButton='Cancel', dismissString='Cancel')
        if choice != 'REPATH TEXTURES':
            log('Canceled; no changes.')
            return
        lines = ['LIVE TEXTURE REPATH RESULTS:']
        cmds.undoInfo(openChunk=True, chunkName='MPR Repath Textures')
        try:
            for item in ready:
                try:
                    # Use exact mapped absolute path. Avoid fuzzy basename search.
                    cmds.setAttr(item['plug'], item['new'], type='string')
                    lines.append('REPATHED: %s -> %s' % (item['plug'], item['new']))
                except Exception as err:
                    lines.append('SKIPPED: %s (%s)' % (item['plug'], err))
        finally:
            cmds.undoInfo(closeChunk=True)
        try:
            cmds.filePathEditor(refresh=True)
            lines.append('Maya File Path Editor cache refreshed.')
        except Exception as err:
            lines.append('Maya File Path Editor refresh warning: %s' % err)
        lines.extend(['', 'Referenced ready nodes skipped: %d' % len(skipped_ref),
                      'No scene was saved. Verify textures and use Save Scene As.'])
        log('\n'.join(lines))
    except Exception as err:
        log('LIVE TEXTURE REPATH ERROR: ' + str(err))


def refresh_texture_editor(*_):
    try:
        cmds.filePathEditor(refresh=True)
        log('Maya File Path Editor cache refreshed.\n'
            'Inspect your textures under Windows > General Editors > File Path Editor.\n'
            'Refresh does not fix missing texture files by itself.')
    except Exception as err:
        log('Maya File Path Editor refresh error: ' + str(err))


def browse_source(*_):
    selected = cmds.fileDialog2(fileMode=3, caption='Select source project folder (if available locally)')
    if selected:
        cmds.textFieldButtonGrp(UI['old'], edit=True, text=norm_text(selected[0]))


def choose_reference(*_):
    names = [node for node, path, loaded in top_level_refs() if not path.startswith('<QUERY FAILED:')]
    if not names:
        log('No top-level references found in the current scene.')
        return
    result = cmds.layoutDialog(title='Choose a reference', ui=lambda: reference_picker(names))
    if result in names:
        cmds.textFieldButtonGrp(UI['one'], edit=True, text=result)


def reference_picker(names):
    cmds.columnLayout(adjustableColumn=True)
    menu = cmds.optionMenu(label='Top-level reference')
    for name in names:
        cmds.menuItem(label=name)
    cmds.button(label='Select', command=lambda *_: cmds.layoutDialog(dismiss=cmds.optionMenu(menu, query=True, value=True)))
    cmds.button(label='Cancel', command=lambda *_: cmds.layoutDialog(dismiss='Cancel'))


def browse_root(*_):
    selected = cmds.fileDialog2(fileMode=3, caption='Select the CURRENT project folder')
    if selected:
        cmds.textFieldButtonGrp(UI['new'], edit=True, text=norm_text(selected[0]))


def choose_shot(*_):
    try:
        if cmds.file(query=True, modified=True):
            log('STOP: Current scene has unsaved changes. Save it first, then open a shot.')
            return
        selected = cmds.fileDialog2(fileMode=1, caption='Open Maya scene (references OFF)',
                                    fileFilter='Maya Scenes (*.ma *.mb)')
        if not selected:
            return
        shot = selected[0]
        if not os.path.isfile(shot):
            raise RuntimeError('Shot file not found: ' + shot)
        old, new = roots()
        if not is_under_root(norm_text(shot), new):
            answer = cmds.confirmDialog(title='Shot outside copied project',
                message=('This shot is outside the selected destination root:\n%s\n\nOpen anyway?' % shot),
                button=['Open', 'Cancel'], defaultButton='Cancel',
                cancelButton='Cancel', dismissString='Cancel')
            if answer != 'Open':
                return
        answer = cmds.confirmDialog(title='Open shot with references OFF',
            message=('Open this shot with NO referenced rigs or models loaded?\n%s\n\n'
                     'This replaces the current (unmodified) scene.' % shot),
            button=['OPEN', 'Cancel'], defaultButton='Cancel',
            cancelButton='Cancel', dismissString='Cancel')
        if answer != 'OPEN':
            return
        cmds.file(shot, open=True, force=True, loadReferenceDepth='none')
        log('OPENED (refs OFF): ' + shot + '\nClick INSPECT next.')
    except Exception as err:
        log('OPEN SHOT ERROR: ' + str(err))


def top_level_refs():
    refs = []
    for node in scene_reference_nodes():
        try:
            if cmds.referenceQuery(node, isNodeReferenced=True):
                continue
            path = cmds.referenceQuery(node, filename=True,
                                       unresolvedName=True, withoutCopyNumber=True)
            loaded = bool(cmds.referenceQuery(node, isLoaded=True))
            refs.append((node, norm_text(path), loaded))
        except Exception as err:
            refs.append((node, '<QUERY FAILED: %s>' % err, False))
    return refs


def inspect_scene(*_):
    try:
        old, new = roots()
        entries = top_level_refs()
        lines = ['CURRENT SCENE TOP-LEVEL REFERENCES:',
                 'Scene: ' + (cmds.file(query=True, sceneName=True) or '<untitled>'), '']
        if not entries:
            lines.append('No top-level references. Open a shot with references OFF.')
        for node, original, loaded in entries:
            mapped = remap(original.encode('utf-8'), old, new)
            target = mapped.decode('utf-8') if mapped is not None else original
            good, status = valid_target(target)
            lines.extend(['%s: %s (%s)' % (node, 'FOUND' if good else status,
                                          'loaded' if loaded else 'unloaded'),
                          '  %s' % original,
                          '  -> %s' % target])
        log('\n'.join(lines))
    except Exception as err:
        log('INSPECT ERROR: ' + str(err))


def repath_scene(*_):
    try:
        old, new = roots()
        pairs = []
        for node, original, loaded in top_level_refs():
            target = remap(original.encode('utf-8'), old, new)
            if target is None:
                continue
            target = target.decode('utf-8')
            ok, why = valid_target(target)
            if not ok:
                raise RuntimeError('%s: %s: %s' % (node, why, target))
            if loaded:
                raise RuntimeError('Unload %s before repathing; no auto-unloading.' % node)
            pairs.append((node, target))
        if not pairs:
            log('No top-level reference paths require mapping. Click INSPECT to verify.')
            return
        answer = cmds.confirmDialog(title='Repath top-level references (NO LOAD)',
            message=('Change %d current-scene reference paths to the destination root?\n'
                     'No reference files will be loaded. Current shot will NOT be saved.' % len(pairs)),
            button=['REPATH', 'Cancel'], defaultButton='Cancel',
            cancelButton='Cancel', dismissString='Cancel')
        if answer != 'REPATH':
            return
        lines = []
        for node, target in pairs:
            try:
                # Autodesk: -loadReferenceDepth 'none' validates/sets reference
                # path without loading the file contents.
                cmds.file(target, loadReference=node, loadReferenceDepth='none')
                lines.append('REPATHED (not loaded): %s -> %s' % (node, target))
            except Exception as err:
                lines.append('FAILED: %s: %s' % (node, err))
                lines.append('Stopped. Inspect before retrying.')
                break
        lines.append('Next: LOAD ONE, then LOAD/RELOAD ALL. Save shot as a NEW version afterward.')
        log('\n'.join(lines))
    except Exception as err:
        log('REPATH ERROR: ' + str(err))


def validated_load_candidates(only_node=None):
    old, new = roots()
    entries = top_level_refs()
    if only_node:
        entries = [entry for entry in entries if entry[0] == only_node]
        if not entries:
            return [], ['Reference node not found: ' + only_node], []
    candidates, problems, warnings = [], [], []
    for node, path, loaded in entries:
        mapped = remap(path.encode('utf-8'), old, new)
        if mapped is not None:
            problems.append('%s: still points to the source root: %s (REPATH first)' % (node, path))
            continue
        ok, status = valid_target(path)
        if not ok:
            problems.append('%s: %s: %s' % (node, status, path))
            continue
        bad, notes = validate_nested(path, old, new)
        problems.extend('%s: %s' % (node, issue) for issue in bad)
        warnings.extend('%s: %s' % (node, note) for note in notes)
        candidates.append((node, path, loaded))
    return candidates, problems, warnings


def show_ref_state():
    lines = []
    for node in scene_reference_nodes():
        try:
            path = cmds.referenceQuery(node, filename=True,
                       unresolvedName=True, withoutCopyNumber=True)
            loaded = bool(cmds.referenceQuery(node, isLoaded=True))
            nested = bool(cmds.referenceQuery(node, isNodeReferenced=True))
            lines.append('  %s [%s, %s] %s' %
                         (node, 'loaded' if loaded else 'UNLOADED',
                          'nested' if nested else 'top', path))
        except Exception as err:
            lines.append('  %s [QUERY ERROR] %s' % (node, err))
    return '\n'.join(lines)


def load_one(*_):
    try:
        node = cmds.textFieldButtonGrp(UI['one'], query=True, text=True).strip()
        if not node:
            log('Enter or choose a reference node first.')
            return
        candidates, problems, warnings = validated_load_candidates(node)
        if problems:
            log('LOAD BLOCKED (no files opened):\n' + '\n'.join(problems))
            return
        lines = []
        if warnings:
            lines.append('WARNINGS:\n' + '\n'.join(warnings))
        if not candidates:
            log('No reference available to load.')
            return
        try:
            cmds.file(loadReference=node, loadReferenceDepth='all')
            loaded = bool(cmds.referenceQuery(node, isLoaded=True))
            lines.append('%s: %s' % (node, 'LOADED' if loaded else 'STILL UNLOADED'))
        except Exception as err:
            lines.append('LOAD FAILED: %s: %s' % (node, err))
        lines.extend(['', 'REFERENCE STATE AFTER ATTEMPT:', show_ref_state()])
        log('\n'.join(lines))
    except Exception as err:
        log('LOAD ONE ERROR: ' + str(err))


def load_all(*_):
    try:
        candidates, problems, warnings = validated_load_candidates()
        if problems:
            log('LOAD ALL BLOCKED. Fix these first:\n' + '\n'.join(problems))
            return
        if not candidates:
            log('No top-level references in the current shot.')
            return
        choice = cmds.confirmDialog(title='Load/Reload ALL reference hierarchies',
            message=('Maya will load/reload %d top-level references and all nested references.\n'
                     'This can still fail or crash if a source Maya file is damaged.\n'
                     'Test one reference first; save a copy of your shot. Continue?' % len(candidates)),
            button=['LOAD ALL', 'Cancel'], defaultButton='Cancel',
            cancelButton='Cancel', dismissString='Cancel')
        if choice != 'LOAD ALL':
            return
        lines = ['LOAD/RELOAD ALL RESULTS:']
        if warnings:
            lines.append('STATIC SCAN WARNINGS:')
            lines.extend(warnings)
        for node, path, was_loaded in candidates:
            try:
                cmds.file(loadReference=node, loadReferenceDepth='all')
                loaded = bool(cmds.referenceQuery(node, isLoaded=True))
                lines.append('%s: %s' % (node, 'LOADED' if loaded else 'UNLOADED AFTER ATTEMPT'))
                if not loaded:
                    lines.append('STOPPED because the last reference did not load.')
                    break
            except Exception as err:
                lines.append('FAILED: %s: %s' % (node, err))
                lines.append('STOPPED on first failure. Other references not attempted.')
                break
        lines.extend(['', 'REFERENCE STATE:', show_ref_state(),
                      '', 'This tool does not save. Use File > Save Scene As after checking your scene.'])
        log('\n'.join(lines))
    except Exception as err:
        log('LOAD ALL ERROR: ' + str(err))


def export_log(*_):
    try:
        selected = cmds.fileDialog2(fileMode=0, caption='Save MPR report',
                                    fileFilter='Text Files (*.txt)')
        if not selected:
            return
        content = cmds.scrollField(UI['log'], query=True, text=True)
        with open(selected[0], 'w', encoding='utf-8') as f:
            f.write(content)
        log('Report saved to: ' + selected[0] + '\n\n' + content)
    except Exception as err:
        log('EXPORT ERROR: ' + str(err))



# ---------------------------------------------------------------------------
# Alembic stages: exact paths, including legacy and layered filename attributes.
# ---------------------------------------------------------------------------
def alembic_tokens(raw):
    begins = re.compile(rb'(?:createNode|select|setAttr)[ \t\r\n]+')
    node_type = ''
    for offset, command in ascii_commands(raw, begins):
        lead = command.lstrip()
        if lead.startswith(b'createNode'):
            m = CREATE_NODE_TYPE.match(command)
            node_type = m.group(1).lower() if m else b''
            continue
        if lead.startswith(b'select'):
            node_type = ''
            continue
        if node_type != b'alembicnode':
            continue
        q = list(QUOTED.finditer(command))
        if len(q) < 3:
            continue
        attr = q[0].group(1).lower()
        typ = q[1].group(1)
        if attr in (b'.fn', b'.abc_file') and typ == b'string':
            values = q[2:3]
        elif attr in (b'.fns', b'.abc_layerfiles') and typ == b'stringArray':
            values = q[2:]
        else:
            continue
        for val in values:
            if norm_bytes(val.group(1)).lower().endswith(b'.abc'):
                yield offset + val.start(1), offset + val.end(1), val.group(1), 'AlembicNode'


def alembic_target_exists(path):
    try:
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            return True, 'EXACT FILE (not validated in Maya)'
    except OSError:
        pass
    return False, 'MISSING OR EMPTY ABC'


def scan_alembic_one(path, oldroot, newroot):
    raw = read_bytes(path)
    result = {
        'path': path,
        'sha': hashlib.sha256(raw).hexdigest(),
        'valid': is_maya_ascii(raw[:512]),
        'entries': [],
        'edits': []
    }
    if not result['valid']:
        return result
    for start, end, token, kind in alembic_tokens(raw):
        current = norm_bytes(token).decode('utf-8', 'replace')
        mapped = remap(token, oldroot, newroot)
        if mapped is not None:
            target = mapped.decode('utf-8', 'replace')
            ok, description = alembic_target_exists(target)
            if ok and mapped != token:
                result['edits'].append((start, end, mapped))
            state = 'READY' if ok else 'MISSING ALEMBIC (' + description + ')'
        else:
            target = None
            if is_under_root(current, newroot):
                ok, description = alembic_target_exists(current)
                state = 'ALREADY LOCAL' if ok else 'LOCAL ALEMBIC MISSING'
            else:
                state = 'OTHER/RELATIVE ALEMBIC PATH - not mapped'
        result['entries'].append((state, kind, current, target))
    return result



def scan_project_alembics(oldroot, newroot):
    oldroot, newroot = validate_roots(clean_root(oldroot), clean_root(newroot))
    if not os.path.isdir(newroot):
        raise RuntimeError('Current project root not found: ' + newroot)
    result = {'old': oldroot, 'new': newroot, 'records': [],
              'invalid': [], 'unreadable': [], 'metadata': 0, 'scanned': 0}
    for directory, dirnames, filenames in os.walk(newroot, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames
                             if d.lower() not in ('__pycache__', '__macosx', '.git')
                             and not os.path.islink(os.path.join(directory, d)))
        for filename in sorted(filenames):
            if filename.startswith('._'):
                result['metadata'] += 1
                continue
            if not filename.lower().endswith('.ma'):
                continue
            fullpath = os.path.join(directory, filename)
            result['scanned'] += 1
            if os.path.islink(fullpath):
                result['unreadable'].append(fullpath + ' (symbolic link skipped)')
                continue
            try:
                rec = scan_alembic_one(fullpath, oldroot, newroot)
                if rec['valid']:
                    result['records'].append(rec)
                else:
                    result['invalid'].append(fullpath)
            except (OSError, ValueError) as err:
                result['unreadable'].append('%s: %s' % (fullpath, err))
    return result



def alembic_plan_text(plan):
    change = [r for r in plan['records'] if r['edits']]
    lines = ['ALEMBIC PREVIEW - NO CHANGES',
             'Source root: ' + plan['old'],
             'Destination root: ' + plan['new'],
             'Scanned .ma files: %d' % plan['scanned'],
             'Editable alembic paths: %d in %d files' %
             (sum(len(r['edits']) for r in change), len(change)),
             'Skipped invalid .ma files: %d; macOS ._ files: %d' %
             (len(plan['invalid']), plan['metadata']), '']
    for rec in plan['records']:
        if not rec['entries']:
            continue
        display = [entry for entry in rec['entries'] if entry[0] not in ('ALREADY LOCAL',)]
        if not display:
            continue
        lines.append('FILE: ' + os.path.relpath(rec['path'], plan['new']))
        for state, kind, current, target in display:
            lines.append('  [%s - %s] %s' % (state, kind, current))
            if target:
                lines.append('      -> ' + target)
    if plan['invalid']:
        lines.append('\nINVALID .ma SOURCES (skipped):')
        lines.extend('  ' + os.path.relpath(x, plan['new']) for x in plan['invalid'])
    if plan['unreadable']:
        lines.append('\nUNREADABLE .ma SOURCES (skipped):')
        lines.extend('  ' + x for x in plan['unreadable'])
    lines.extend(['', 'Only supported alembic path attributes in valid .ma are edited.',
                  'Existing .abc files are NEVER copied or renamed.',
                  'Referenced .mb interiors, reference edits and unknown plugin nodes are not handled.'])
    return '\n'.join(lines)



def preview_disk_alembics(*_):
    try:
        log(alembic_plan_text(scan_project_alembics(*roots())))
    except Exception as err:
        log('ALEMBIC DISK PREVIEW ERROR: ' + str(err))



def repair_disk_alembics(*_):
    try:
        if not safe_for_disk_edit():
            log('STOP: Alembic disk repair requires an UNTITLED Maya scene'
                ' with NO references. Save your shot, then File > New Scene.')
            return
        plan = scan_project_alembics(*roots())
        changes = [r for r in plan['records'] if r['edits']]
        if not changes:
            log('No fixable alembic paths in supported Maya ASCII nodes.\n'
                + alembic_plan_text(plan))
            return
        count = sum(len(r['edits']) for r in changes)
        answer = cmds.confirmDialog(
            title='Repair alembic paths in copied .ma files',
            message=('Modify %d copied .ma files (%d alembic paths)?\n'
                     'Each modified file gets a verified backup.\n'
                     'No files will load. Nothing in Maya will be saved.\n'
                     'Use a working copy or keep an independent backup. Proceed?' %
                     (len(changes), count)),
            button=['REPAIR ALEMBICS', 'Cancel'], defaultButton='Cancel',
            cancelButton='Cancel', dismissString='Cancel')
        if answer != 'REPAIR ALEMBICS':
            log('Canceled; no changes.')
            return
        lines = ['ALEMBIC DISK REPAIR RESULTS:']
        for rec in changes:
            try:
                backup = patch_one(rec)
                lines.append('REPAIRED %s (%d alembic paths)' %
                             (os.path.relpath(rec['path'], plan['new']), len(rec['edits'])))
                lines.append('  Backup: ' + backup)
            except Exception as err:
                lines.append('STOPPED: ' + str(err))
                lines.append('Previously changed files have individual backups.')
                log('\n'.join(lines))
                return
        after = scan_project_alembics(*roots())
        remaining = sum(len(r['edits']) for r in after['records'])
        lines.extend(['Remaining ready-to-repair: %d' % remaining,
                      'Next: open the relevant scene and inspect Alembic nodes.',
                      'Alembic nodes stored in .mb or unsupported plugins need separate repair.'])
        log('\n'.join(lines) + '\n\n' + alembic_plan_text(after))
    except Exception as err:
        log('ALEMBIC DISK REPAIR ERROR: ' + str(err))





def live_alembic_plan():
    old, new = roots()
    items = []
    for node in cmds.ls(type='AlembicNode') or []:
        item = {'node': node, 'changes': [], 'notes': [], 'blocked': False}
        try:
            if cmds.referenceQuery(node, isNodeReferenced=True):
                item['blocked'] = True
                item['notes'].append('Referenced node: repair its source scene instead.')
            for attr, typ in [('abc_File', 'string'), ('abc_layerFiles', 'stringArray')]:
                plug = node + '.' + attr
                if not cmds.objExists(plug):
                    continue
                raw = cmds.getAttr(plug)
                values = list(raw or []) if typ == 'stringArray' else [raw or '']
                updated = list(values)
                for i, value in enumerate(values):
                    if not value:
                        continue
                    mapped = remap(value.encode('utf-8'), old, new)
                    if mapped is None:
                        resolved = cmds.workspace(expandName=value)
                        ok, note = alembic_target_exists(resolved)
                        item['notes'].append('%s: %s [%s]' % (attr, value, note))
                        if not ok:
                            item['blocked'] = True
                        continue
                    target = mapped.decode('utf-8')
                    ok, note = alembic_target_exists(target)
                    item['notes'].append('%s: %s -> %s [%s]' % (attr, value, target, note))
                    if not ok:
                        item['blocked'] = True
                    else:
                        updated[i] = target
                if updated != values:
                    if not cmds.getAttr(plug, settable=True):
                        item['blocked'] = True
                        item['notes'].append('Not writable: ' + plug)
                    item['changes'].append((plug, typ, values, updated))
        except Exception as err:
            item['blocked'] = True
            item['notes'].append('QUERY ERROR: ' + str(err))
        items.append(item)
    return items


def alembic_live_report(items):
    lines = ['CURRENT SCENE ALEMBIC PATHS - read only',
             'Nodes: %d; ready: %d' % (len(items), sum(bool(x['changes']) and not x['blocked'] for x in items))]
    for item in items:
        lines.append('\n%s [%s]' % (item['node'], 'BLOCKED' if item['blocked'] else ('READY' if item['changes'] else 'NO CHANGE')))
        lines.extend('  ' + x for x in item['notes'])
    return '\n'.join(lines)


def preview_scene_alembics(*_):
    try:
        log(alembic_live_report(live_alembic_plan()))
    except Exception as err:
        log('ALEMBIC INSPECTION ERROR: ' + str(err))


def set_alembic_values(plug, typ, values):
    if typ == 'stringArray':
        cmds.setAttr(plug, len(values), *values, type='stringArray')
    else:
        cmds.setAttr(plug, values[0], type='string')


def repath_scene_alembics(*_):
    try:
        items = live_alembic_plan()
        ready = [x for x in items if x['changes'] and not x['blocked']]
        if not ready:
            log('No writable Alembic nodes ready.\n' + alembic_live_report(items))
            return
        choice = cmds.confirmDialog(title='Repath Alembic caches',
            message='Update %d Alembic nodes in memory? Referenced, missing and locked paths are protected. No scene will be saved.' % len(ready),
            button=['REPATH', 'Cancel'], defaultButton='Cancel', cancelButton='Cancel', dismissString='Cancel')
        if choice != 'REPATH':
            return
        lines = []
        cmds.undoInfo(openChunk=True, chunkName='MPR Repath Alembics')
        try:
            for item in ready:
                attempted = []
                try:
                    for plug, typ, before, after in item['changes']:
                        attempted.append((plug, typ, before))
                        set_alembic_values(plug, typ, after)
                    lines.append('REPATHED: ' + item['node'])
                except Exception as err:
                    lines.append('FAILED: %s: %s' % (item['node'], err))
                    for plug, typ, before in reversed(attempted):
                        try:
                            set_alembic_values(plug, typ, before)
                        except Exception as rollback:
                            lines.append('ROLLBACK FAILED: %s: %s' % (plug, rollback))
                    lines.append('Stopped. Inspect before continuing.')
                    break
        finally:
            cmds.undoInfo(closeChunk=True)
        log('\n'.join(lines) + '\n\n' + alembic_live_report(live_alembic_plan()) +
            '\nNo scene saved. Scrub timeline, verify geometry, then Save As.')
    except Exception as err:
        log('ALEMBIC REPATH ERROR: ' + str(err))



def show():
    if cmds is None:
        raise RuntimeError('Open this UI inside Maya > Script Editor > Python tab.')
    if cmds.window(WINDOW_NAME, exists=True):
        cmds.deleteUI(WINDOW_NAME)
    cmds.window(WINDOW_NAME, title='Maya Project Relinker | External Drive Paths | v0.1.0',
                widthHeight=(1000, 840), sizeable=True)
    cmds.scrollLayout(childResizable=True)
    cmds.columnLayout(adjustableColumn=True, rowSpacing=6, columnOffset=('both', 12))
    cmds.text(label='EXTERNAL DRIVE PATH MAPPING | macOS /Volumes/Drive/Project <-> Windows E:/Project',
              align='left', font='boldLabelFont')
    cmds.text(label='Enter the stored source path (it may be offline). Browse to the project on this computer.', align='left')
    cmds.text(label='A. REPAIR PROJECT FILES - untitled scene, no references. Preview first.',
              align='left', font='boldLabelFont')
    UI['old'] = cmds.textFieldButtonGrp(label='Stored source root', text='',
                                      buttonLabel='Browse', buttonCommand=browse_source, adjustableColumn=2)
    UI['new'] = cmds.textFieldButtonGrp(label='Current project root', text='',
                                      buttonLabel='Browse', buttonCommand=browse_root,
                                      adjustableColumn=2)
    cmds.rowLayout(numberOfColumns=2, adjustableColumn=1)
    cmds.button(label='1  PREVIEW ALL REFERENCES (read only)', height=37, command=preview)
    cmds.button(label='2  REPAIR .ma ON DISK (BACKUPS)', height=37, command=repair_on_disk)
    cmds.setParent('..')
    cmds.separator(height=12)
    cmds.text(label='B. SHOT REFERENCES - open shot with all references OFF, then repath.',
              align='left', font='boldLabelFont')
    cmds.button(label='3  OPEN SHOT (references OFF)', height=34, command=choose_shot)
    cmds.rowLayout(numberOfColumns=2, adjustableColumn=1)
    cmds.button(label='4  INSPECT CURRENT SHOT', height=34, command=inspect_scene)
    cmds.button(label='5  REPATH CURRENT SHOT (NO LOAD)', height=34, command=repath_scene)
    cmds.setParent('..')
    cmds.separator(height=8)
    cmds.text(label='C. LOAD - test one reference first; Load All stops at first failure.',
              align='left', font='boldLabelFont')
    UI['one'] = cmds.textFieldButtonGrp(label='Reference node to test', text='',
                                      buttonLabel='Choose', buttonCommand=choose_reference, adjustableColumn=2)
    cmds.rowLayout(numberOfColumns=2, adjustableColumn=1)
    cmds.button(label='6  LOAD ONE (+ nested references)', height=34, command=load_one)
    cmds.button(label='7  LOAD / RELOAD ALL (+ nested)', height=34, command=load_all)
    cmds.setParent('..')
    cmds.separator(height=12)
    cmds.text(label='D. TEXTURES ON DISK - preview and repair textures in all project .ma files (untitled scene).',
              align='left', font='boldLabelFont')
    cmds.rowLayout(numberOfColumns=2, adjustableColumn=1)
    cmds.button(label='8  PREVIEW TEXTURES IN ALL .ma (read only)', height=34, command=preview_disk_textures)
    cmds.button(label='9  REPAIR TEXTURES IN .ma (BACKUPS)', height=34, command=repair_disk_textures)
    cmds.setParent('..')
    cmds.separator(height=8)
    cmds.text(label='E. TEXTURES IN OPEN SHOT - load required references first; preview before repathing.',
              align='left', font='boldLabelFont')
    UI['texture_ref_overrides'] = cmds.checkBox(
        label='Advanced: allow texture reference edits in current shot (NOT recommended)', value=False)
    cmds.rowLayout(numberOfColumns=2, adjustableColumn=1)
    cmds.button(label='10  INSPECT LOADED TEXTURES', height=34, command=preview_scene_textures)
    cmds.button(label='11  REPATH LOADED TEXTURES (NO SAVE)', height=34, command=repath_scene_textures)
    cmds.setParent('..')
    cmds.button(label='12  REFRESH MAYA FILE PATH EDITOR', height=29, command=refresh_texture_editor)
    cmds.separator(height=12)
    cmds.text(label='F. ALEMBIC ON DISK - preview / repair copied .ma files from untitled scene.',
              align='left', font='boldLabelFont')
    cmds.rowLayout(numberOfColumns=2, adjustableColumn=1)
    cmds.button(label='13  PREVIEW ALEMBIC PATHS IN ALL .ma', height=34, command=preview_disk_alembics)
    cmds.button(label='14  REPAIR ALEMBIC PATHS (BACKUPS)', height=34, command=repair_disk_alembics)
    cmds.setParent('..')
    cmds.separator(height=8)
    cmds.text(label='G. ALEMBIC IN OPEN SCENE - inspect first, no automatic save.',
              align='left', font='boldLabelFont')
    cmds.rowLayout(numberOfColumns=2, adjustableColumn=1)
    cmds.button(label='15  INSPECT LOADED ALEMBIC NODES', height=34, command=preview_scene_alembics)
    cmds.button(label='16  REPATH LOADED ALEMBICS (NO SAVE)', height=34, command=repath_scene_alembics)
    cmds.setParent('..')
    cmds.button(label='EXPORT REPORT AS .txt', height=28, command=export_log)
    UI['log'] = cmds.scrollField(editable=False, wordWrap=False, height=310,
      text=('Begin with an untouched COPY of your project.\n'
            'Example: /Volumes/StudioSSD/MyProject -> E:/MyProject (or reverse).\n'
            'The same external disk can be used on both systems; keep an independent backup.\n'
            'Type the stored source root even if it does not exist on this OS. Browse to the current project root.\n'
            '1 Preview -> 2 Repair on disk from untitled no-ref Maya scene.\n'
            '3 Open shot refs OFF -> 4 Inspect -> 5 Repath -> 6 Load ONE -> 7 Load All.\n'
            '8-9 Preview/repair .ma texture paths; 10-11 inspect/repath loaded texture nodes.\n'
            '13-14 Preview/repair .ma Alembic paths; 15-16 inspect/repath loaded Alembic nodes.\n'
            'Never saves a Maya shot. Skips ._ files, invalid .ma, and .mb interiors.'))
    cmds.setParent('..')  # columnLayout
    cmds.showWindow(WINDOW_NAME)


if __name__ == '__main__':
    if cmds is None:
        print('Maya Project Relinker imported outside Maya. Core functions available for tests.')
    else:
        show()
