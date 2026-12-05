#!/usr/bin/env python3
"""Single standalone Catalyst 3850 INSTALL-mode upgrade training script."""
import os
import ipaddress
import subprocess
import shutil
import sys
import json
import fcntl
import logging
import re
import time
from datetime import datetime
from pathlib import Path
from netmiko import ConnectHandler

# Dedicated lab switch credentials. Do not publish to GitHub.
device = {
    "device_type": "cisco_xe",
    "host": "",
    "username": "admin",
    "password": "cisco123",
    "secret": "cisco123",
    "conn_timeout": 8,
    "auth_timeout": 8,
    "banner_timeout": 8,
    "ssh_strict": False,
    "system_host_keys": False,
}

CURRENT = '16.12.05b'
TARGET = '16.12.14'
IMAGE = f'cat3k_caa-universalk9.{TARGET}.SPA.bin'
EXPECTED_IMAGE_SIZE = 482707791  # Observed size of this exact lab image; not a checksum.
SAFETY_MARGIN = 50 * 1024 * 1024
REBOOT_TIMEOUT = 1200
RETRY_INTERVAL = 15
COMMANDS = [
    'show clock', 'show version', 'show inventory', 'show switch',
    'show boot', 'show install summary', 'dir flash:',
    'show ip interface brief', 'show interfaces status',
    'show interfaces counters errors', 'show vlan brief',
    'show etherchannel summary', 'show spanning-tree summary',
    'show ip route', 'show ip ospf neighbor', 'show ip bgp summary',
    'show standby brief', 'show vrrp brief', 'show environment all',
    'show logging', 'show running-config', 'show startup-config',
]
ERROR = re.compile(r'%\s*(Invalid input|Incomplete command|Ambiguous command|Error)|\bFAILED\b', re.I)


def approve(message):
    answer = input(message + ' [y/n]: ')
    if answer not in ('y', 'n'):
        raise RuntimeError('Invalid input: only lowercase y or n accepted. Disconnecting.')
    return answer == 'y'


def connect(device):
    conn = ConnectHandler(**device)
    try:
        conn.enable()
        return conn
    except Exception:
        conn.disconnect()
        raise


def collect(conn, folder, stage):
    results = {}
    with (folder / f'{stage}.txt').open('w') as report:
        for command in COMMANDS:
            logging.info('%s: %s', stage, command)
            output = conn.send_command(command, read_timeout=90)
            results[command] = output
            report.write(f'\n{"=" * 70}\n{command}\n{"=" * 70}\n{output}\n')
            report.flush()
    return results


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def normalize_version(version):
    return re.sub(r'\d+', lambda m: str(int(m.group())), version.lower())


def version_matches(output, version):
    match = re.search(r'Cisco IOS XE Software, Version\s+(\S+)', output, re.I)
    return bool(match and normalize_version(match.group(1)) == normalize_version(version))


def interactive_cli():
    """Native OpenSSH owns the terminal until the engineer types exit."""
    require(sys.stdin.isatty() and sys.stdout.isatty(), 'Maintenance requires an interactive terminal')
    require(shutil.which('ssh'), 'OpenSSH client not found; install openssh-client')
    print('\nOpening separate maintenance SSH session.', flush=True)
    print('Enter your SSH password if prompted. Use enable if necessary.', flush=True)
    print('Use normal Cisco commands. Type exit at the EXEC prompt when finished.', flush=True)
    print('Do not reload, change boot settings or delete active packages.', flush=True)
    result = subprocess.run(['ssh', '-tt', '-o', 'ConnectTimeout=10',
                             '-o', 'ServerAliveInterval=30',
                             '-o', 'StrictHostKeyChecking=ask',
                             f"{device['username']}@{device['host']}"])
    require(result.returncode == 0, f'Maintenance SSH ended with status {result.returncode}; inspect device before retry')
    print('\nMaintenance SSH closed. Returning to Python automation.', flush=True)


def flash_status(flash):
    require(not ERROR.search(flash), 'Unable to read flash directory')
    free = re.search(r'([\d,]+)\s+bytes free', flash)
    require(free, 'Unable to identify available flash space')
    free_bytes = int(free.group(1).replace(',', ''))
    image = re.search(r'^\s*\d+\s+-\S+\s+([\d,]+)\s+.*\s'
                      + re.escape(IMAGE) + r'\s*$', flash, re.M)
    size = int(image.group(1).replace(',', '')) if image else None
    required = EXPECTED_IMAGE_SIZE + SAFETY_MARGIN
    # Before copying, include the space needed to store the binary itself.
    if size is None:
        required += EXPECTED_IMAGE_SIZE
    return size, free_bytes, required


def prepare_flash(conn, folder, live):
    attempt = 0
    try:
        while True:
            attempt += 1
            flash = conn.send_command('dir flash:', read_timeout=90)
            (folder / f'flash_check_{attempt}.txt').write_text(flash)
            (folder / 'image_availability.txt').write_text(flash)
            size, free, required = flash_status(flash)
            logging.info('Required image: %s', IMAGE)
            logging.info('Image status: %s', 'MISSING' if size is None else
                         'AVAILABLE' if size == EXPECTED_IMAGE_SIZE else 'SIZE MISMATCH')
            logging.info('Available flash: %.2f MiB; preliminary requirement: %.2f MiB',
                         free / 1024**2, required / 1024**2)
            if size == EXPECTED_IMAGE_SIZE and free >= required:
                live['dir flash:'] = flash
                validate(live, True)
                return conn, live
            print('Manual maintenance required. No files will be deleted automatically.')
            print('Example copy command (adjust source and VRF as needed):')
            print(f'copy tftp://172.27.100.2/{IMAGE} flash: vrf Mgmt-vrf')
            require(approve('Open interactive CLI for image copy or storage maintenance?'), 'Cancelled')
            conn.disconnect()
            interactive_cli()
            require(approve('Have you completed the image copy or storage maintenance?'), 'Cancelled')
            conn = connect(device)
            try:
                live = snapshot(conn, folder, f'after_maintenance_{attempt}')
            except BaseException:
                conn.disconnect()
                raise
            validate(live, False)
            require(state(live) == 'add', 'Installation state changed during maintenance; stop and rerun')
            require(not re.search(r'cat3k_caa-\S+\.' + re.escape(TARGET) +
                                  r'\.SPA\.pkg', live['dir flash:']),
                    'Unregistered target packages detected; manual review required')
            # Never trust the engineer confirmation alone; loop and recheck flash.

    except BaseException:
        conn.disconnect()
        raise


def validate(data, needs_add):
    version = data['show version']
    require('WS-C3850-24P' in version, 'Unexpected hardware model')
    require(version_matches(version, CURRENT) or version_matches(version, TARGET), 'Unexpected IOS version')
    require(re.search(r'\bINSTALL\b', version), 'Not in INSTALL mode')
    members = re.findall(r'^\s*\*?\s*\d+\s+(?:Active|Standby|Member)\b', data['show switch'], re.M | re.I)
    require(len(members) == 1, 'Standalone switch not confirmed')
    boot = data['show boot']
    boot_lines = re.findall(r'^\s*BOOT variable\s*=\s*(.+)$', boot, re.M | re.I)
    require(boot_lines and all(re.fullmatch(r'flash:/?packages\.conf;?', x.strip(), re.I) for x in boot_lines), 'Boot variable is not exclusively flash:packages.conf')
    require(not re.search(r'Manual Boot\s*=\s*yes', boot, re.I), 'Manual boot enabled')
    if not needs_add:
        return
    flash = data['dir flash:']
    image = re.search(r'^\s*\d+\s+-\S+\s+([\d,]+)\s+.*\s' + re.escape(IMAGE) + r'\s*$', flash, re.M)
    require(image, 'Unable to identify target image size in flash')
    free = re.search(r'([\d,]+)\s+bytes free', flash)
    require(free, 'Unable to identify available flash space')
    image_size = int(image.group(1).replace(',', ''))
    free_bytes = int(free.group(1).replace(',', ''))
    required_free = image_size + SAFETY_MARGIN
    require(image_size == EXPECTED_IMAGE_SIZE, 'Target image size differs from expected size')
    logging.info('Target image size: %.2f MiB', image_size / 1024**2)
    logging.info('Available flash: %.2f MiB', free_bytes / 1024**2)
    logging.info('Preliminary required flash: %.2f MiB', required_free / 1024**2)
    require(free_bytes >= required_free, 'Insufficient flash; review cleanup manually')
    logging.info('Preliminary storage check passed; Cisco installer must validate actual space requirements')
    logging.info('Flash storage and critical prerequisites passed')


def install(conn, folder, stage, command):
    prompt = conn.find_prompt().strip()
    conn.clear_buffer()
    pending = ''
    recognized = False
    approved = False
    success = False
    deadline = time.monotonic() + 1800
    with (folder / f'{stage}.txt').open('w') as report:
        conn.write_channel(command + '\n')
        while time.monotonic() < deadline:
            try:
                chunk = conn.read_channel()
            except (EOFError, OSError):
                if stage == 'activate' and approved:
                    return
                raise
            if not chunk:
                if not conn.remote_conn.transport.is_active():
                    require(stage == 'activate' and approved, 'Unexpected SSH loss')
                    return
                time.sleep(0.5)
                continue
            clean = chunk.replace('\x00', '')
            print(clean, end='', flush=True)
            report.write(clean)
            report.flush()
            pending += clean
            if re.search(r'This operation may require a reload of the system\.\s*Do you want to proceed\?', pending, re.I):
                recognized = True
            if re.search(r'SUCCESS:\s*install_' + stage + r'\b', pending, re.I):
                success = True
            require(not ERROR.search(pending), 'Installer error; inspect stage log')
            pending = pending[-16000:]
            if re.search(r'\[y/n(?:/q)?\]\s*$', pending, re.I):
                if approved and re.fullmatch(r'(?:\s*\[y/n\]\s*)+', pending, re.I):
                    pending = ''
                    continue
                require(stage == 'activate' and recognized and not approved and re.search(r'\[y/n\]\s*$', pending, re.I), 'Unknown confirmation; disconnecting')
                # Invalid input raises before any answer is sent to Cisco.
                answer = approve('Approve Cisco activation and reload?')
                conn.write_channel(('y' if answer else 'n') + '\n')
                require(answer, 'Engineer declined activation')
                approved = True
                pending = ''
            elif stage == 'activate' and approved and re.search(r'Install will reload the system now', pending, re.I):
                return
            elif pending.rstrip().endswith(prompt):
                require(success, 'No confirmed installer success; inspect log')
                require(stage != 'activate' or approved, 'Activation not approved')
                return
    raise RuntimeError('Installer timed out; inspect console before retry')


def state(data):
    summary = data['show install summary']
    require(not ERROR.search(summary), 'Cannot read install state')
    rows = re.findall(r'^\s*IMG\s+([I U C D])\s+(\S+)\s*$', summary, re.M)
    def matches(v, base):
        return v == base or v.startswith(base + '.')
    old = [s for s,v in rows if matches(v,CURRENT)]
    new = [s for s,v in rows if matches(v,TARGET)]
    require(len(rows) == len(old)+len(new), 'Unexpected installed image')
    version = data['show version']
    if version_matches(version, CURRENT) and old == ['C']:
        if new == ['I']:
            return 'activate'
        if not new:
            return 'add'
    if version_matches(version, TARGET):
        if new == ['C'] and all(s == 'I' for s in old):
            return 'done'
        if new == ['U'] and all(s in ('D','I') for s in old):
            return 'commit'
    raise RuntimeError('Inconsistent install state; manual review required')


def snapshot(conn, folder, name):
    data = {c: conn.send_command(c, read_timeout=90) for c in ('show version','show install summary','show boot','show switch','dir flash:','show install log')}
    (folder / (name + '.txt')).write_text('\n\n'.join(c+'\n'+v for c,v in data.items()))
    return data


def checkpoint(path, stage):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps({'host':device['host'],'target':TARGET,'stage':stage,'time':datetime.now().isoformat()}, indent=2))
    tmp.replace(path)


def wait_for_device(device):
    deadline = time.monotonic() + REBOOT_TIMEOUT
    time.sleep(15)
    while time.monotonic() < deadline:
        conn = None
        try:
            logging.info('Checking SSH reachability (%ds remaining)', max(0, int(deadline - time.monotonic())))
            conn = connect(device)
            output = conn.send_command('show version', read_timeout=15)
            if version_matches(output, TARGET):
                logging.info('Device reachable on target IOS')
                return conn
            logging.warning('SSH reachable but target IOS not running yet')
        except Exception as exc:
            logging.info('Device not ready: %s', exc)
        if conn:
            conn.disconnect()
        time.sleep(min(RETRY_INTERVAL, max(0, deadline - time.monotonic())))
    raise RuntimeError('Target IOS not reachable within monitoring window; check console and allow additional boot time')


def main():
    print('=' * 60)
    print('        CISCO CATALYST 3850 IOS UPGRADE AUTOMATION V3')
    print('=' * 60)
    try:
        address = ipaddress.IPv4Address(input('Enter device management IP address: ').strip())
    except (ValueError, EOFError, KeyboardInterrupt):
        print('Invalid or cancelled IPv4 input. No SSH connection attempted.')
        return 1
    device['host'] = str(address)
    print(f"Connecting to {device['host']}...")
    os.umask(0o077)
    root = Path('upgrade_reports')
    root.mkdir(mode=0o700, exist_ok=True)
    folder = root / (device['host'] + '_' + datetime.now().strftime('%Y%m%d_%H%M%S_%f'))
    folder.mkdir(mode=0o700)
    cp = root / f"checkpoint_{device['host']}_{TARGET}.json"
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s', handlers=[logging.StreamHandler(), logging.FileHandler(folder / 'activity.log')])
    conn = None
    lock = (root / f"{device['host']}.lock").open('a')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        previous = json.loads(cp.read_text()) if cp.exists() else {}
        logging.info('Previous checkpoint: %s', previous.get('stage', 'none'))
        conn = connect(device)
        pre = collect(conn, folder, 'pre_checks')
        live = snapshot(conn, folder, 'initial_state')
        stage = state(live)
        initial_stage = stage
        validate(live, False)
        logging.info('Live recovery stage: %s', stage)
        if stage == 'add':
            # Files alone cannot establish that ADD is registered.
            if re.search(r'cat3k_caa-\S+\.' + re.escape(TARGET) + r'\.SPA\.pkg', live['dir flash:']) or previous.get('stage') in ('add_started','add_complete','activate_started','commit_started'):
                raise RuntimeError('Target files or interrupted checkpoint exist but no registered inactive target. Inspect install log/console; no automatic cleanup or retry.')
            conn, live = prepare_flash(conn, folder, live)
            require(approve('Start ADD after reviewing pre-checks and rollback readiness?'), 'Cancelled')
            checkpoint(cp, 'add_started')
            install(conn, folder, 'add', f'install add file flash:{IMAGE}')
            live = snapshot(conn, folder, 'after_add')
            require(state(live) == 'activate', 'ADD not registered as inactive')
            checkpoint(cp, 'add_complete')
            stage = 'activate'
        if stage == 'activate':
            require(approve('Target is registered inactive. Start activation in approved change window?'), 'Cancelled')
            output = conn.save_config()
            (folder / 'save_config.txt').write_text(output)
            require('[OK]' in output and not ERROR.search(output), 'Configuration save not confirmed')
            checkpoint(cp, 'activate_started')
            install(conn, folder, 'activate', 'install activate')
            conn.disconnect()
            conn = None
            conn = wait_for_device(device)
            live = snapshot(conn, folder, 'after_activate')
            stage = state(live)
            require(stage in ('commit','done'), 'Activation not verified')
        if stage == 'commit':
            logging.info('Review auto-abort timer and operational health before commit')
            print(live['show install summary'])
            collect(conn, folder, 'pre_commit_checks')
            require(approve('Commit verified running target IOS?'), 'Cancelled; auto-abort may roll back')
            checkpoint(cp, 'commit_started')
            install(conn, folder, 'commit', 'install commit')
        post = collect(conn, folder, 'post_checks')
        require(state(post) == 'done', 'Committed target not verified')
        validate(post, False)
        checkpoint(cp, 'complete')
        running = re.search(r'Cisco IOS XE Software, Version\s+(\S+)', post['show version'], re.I).group(1)
        hostname = conn.find_prompt().strip().rstrip('#>')
        skipped = initial_stage == 'done'
        status = 'SKIPPED' if skipped else 'COMPLETED'
        message = (f'Device is already running the target IOS version {running}.' if skipped
                   else f'Device is now running the target IOS version {running}.')
        summary = '\n'.join([
            '=' * 60, '                 IOS UPGRADE STATUS', '=' * 60,
            f'Hostname          : {hostname}',
            f"Management IP     : {device['host']}",
            f'Current Version   : {running}', f'Target Version    : {TARGET}',
            'Installation Mode : INSTALL', 'Package Status    : Activated & Committed',
            f'Upgrade Status    : {status}', '', message,
            'The installation is successfully committed.',
            'No further upgrade or reload is required.',
            'IOS version and commit verification completed successfully.',
            'Review operational pre/post differences separately.', '=' * 60,
        ])
        logging.info('\n%s', summary)
        (folder / 'upgrade_status.txt').write_text(summary + '\n')
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        logging.error('Activity stopped / manual review required: %s', exc)
        return 1
    finally:
        try:
            if conn:
                conn.disconnect()
        finally:
            lock.close()
            print(f'Reports: {folder.resolve()}')


if __name__ == '__main__':
    raise SystemExit(main())