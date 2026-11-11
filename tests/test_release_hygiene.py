"""Distributable files stay generic, and the user guide matches the implementation."""
import csv
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess

import pytest
import typer.main

from app import raster
from app.cli import app

ROOT = Path(__file__).resolve().parents[1]
GUIDE = (ROOT / 'SETUP_AND_USAGE.md').read_text(encoding='utf-8')
# Truncated SHA-256 of words that identified a previous private installation (names, domains,
# accounts, prospects). Stored as hashes so this file does not contain them either.
BANNED = {'1c5e35abd829553d', 'd7ebbbb5e2bd3825', 'd3768aa924677985', 'e1b94043647d87f8', 'b02513ab36dcdbe0',
          '0d2bf261b9cc17df', '1a3e88bfc973a18b', '7efea7023911178c', '1b604492cfe250c2', '567781541aa1d043',
          'c6c3fa689e291bba', '08f124e9a925adce'}
PERSONAL_PATH = re.compile(r'[A-Za-z]:\\+Users\\+[A-Za-z]|/Users/[A-Za-z]|/home/[a-z]')
PRIVATE = {'.git', 'input', 'data', 'output', 'private-leads', 'node_modules'}


def distributable():
    for path in ROOT.rglob('*'):
        parts = path.relative_to(ROOT).parts
        if (not path.is_file() or parts[0] in PRIVATE or parts[0].startswith('.venv')
                or '__pycache__' in parts or '.pytest_cache' in parts
                or parts[0] == 'config' and not path.name.endswith('.example.json')):
            continue
        yield path


def words(text):
    for token in re.findall(r'[a-z0-9@._-]+', text.lower()):
        yield token
        yield from (x for x in re.split(r'[@._-]+', token) if x)


def test_no_private_identity_or_machine_paths_in_distributable_files():
    problems = []
    for path in distributable():
        text = path.read_text(encoding='utf-8', errors='replace')
        if any(hashlib.sha256(w.encode()).hexdigest()[:16] in BANNED for w in set(words(text))):
            problems.append((str(path.relative_to(ROOT)), 'private identity'))
        if PERSONAL_PATH.search(text):
            problems.append((str(path.relative_to(ROOT)), 'personal path'))
    assert problems == []


def test_no_credentials_databases_or_real_inputs_are_shipped():
    shipped = {p.relative_to(ROOT).as_posix() for p in distributable()}
    assert not [p for p in shipped if re.search(r'\.(db|sqlite3?|pem|key|p12|pfx|log)$|(^|/)\.env$', p)]
    assert not [p for p in shipped if 'credential' in p.lower() or 'token' in Path(p).name.lower()]
    csvs = [p for p in shipped if p.endswith('.csv')]
    assert not [p for p in csvs if not p.startswith(('examples/', 'email-research/data/'))]
    # The research pack's tables cite public sources; they are never contact lists.
    assert not [p for p in csvs if p.startswith('email-research/')
                and re.search(r'[\w.+-]+@[\w-]+\.[\w.-]+', (ROOT / p).read_text(encoding='utf-8'))]
    ignored = (ROOT / '.gitignore').read_text(encoding='utf-8')
    for rule in ('config/*', '!config/*.example.json', 'input/', 'data/', 'output/', '.env', '*.db'):
        assert rule in ignored.splitlines()


def cli_commands():
    command = typer.main.get_command(app)
    return {name: {o for p in cmd.params for o in p.opts + p.secondary_opts} | {'--help'}
            for name, cmd in command.commands.items()}


def test_guide_documents_every_command_and_only_real_options():
    commands = cli_commands()
    documented = set(re.findall(r'^### `([a-z][a-z-]+)`', GUIDE, re.M))
    assert documented == set(commands)
    lines, problems = GUIDE.splitlines(), []
    for i, line in enumerate(lines):
        uses = [(m.group(1), m.group(2)) for m in re.finditer(r'-m app ([a-z][a-z-]+)(.*)', line)]
        for m in re.finditer(r"'app', '([a-z][a-z-]+)'(.*)", line):
            rest, j = m.group(2), i + 1
            while j < len(lines) and lines[j].startswith(' ') and "'--" in lines[j]:
                rest += lines[j]; j += 1
            uses.append((m.group(1), rest))
        for name, rest in uses:
            if name not in commands:
                problems.append((i + 1, name))
            else:
                problems += [(i + 1, name, o) for o in re.findall(r'(?<![\w-])(--[a-z][a-z0-9-]*)', rest) if o not in commands[name]]
    assert problems == []


def test_guide_links_and_referenced_files_exist():
    headings = {re.sub(r'[^a-z0-9 -]', '', h.strip().lower()).replace(' ', '-')
                for h in re.findall(r'^#+ (.+)$', GUIDE, re.M)}
    assert sorted(set(re.findall(r'\]\(#([^)]+)\)', GUIDE)) - headings) == []
    # Shipped files only; config/*.json without .example are created by the user.
    for name in re.findall(r'`((?:examples|config|scripts|docs)[\\/][\w./\\-]+\.(?:json|csv|svg|ps1|py|md))`', GUIDE):
        if name.startswith('config') and not name.endswith('.example.json'):
            continue
        assert (ROOT / name.replace('\\', '/')).is_file(), name
    assert 'SETUP_AND_USAGE.md' in (ROOT / 'README.md').read_text(encoding='utf-8').split('\n', 5)[2]


@pytest.mark.skipif(shutil.which('pwsh') is None, reason='PowerShell 7 (pwsh) is not installed')
def test_guide_powershell_blocks_parse(tmp_path):
    blocks = re.findall(r'```powershell\n(.*?)```', GUIDE, re.S)
    assert blocks and not any(line.rstrip().endswith('`') for block in blocks for line in block.splitlines())
    for number, block in enumerate(blocks):
        (tmp_path / f'{number:03d}.ps1').write_text(block, encoding='utf-8')
    checker = tmp_path / 'check.ps1.txt'
    checker.write_text("param([string]$Folder)\n$bad = 0\n"
                       "foreach ($f in Get-ChildItem -LiteralPath $Folder -Filter *.ps1) { $t = $null; $e = $null; "
                       "[void][System.Management.Automation.Language.Parser]::ParseFile($f.FullName, [ref]$t, [ref]$e); "
                       "if ($e.Count) { $bad++; Write-Output $f.Name } }\nexit $bad\n", encoding='utf-8')
    runner = tmp_path / 'runner' / 'check.ps1'
    runner.parent.mkdir()
    runner.write_text(checker.read_text(encoding='utf-8'), encoding='utf-8')
    result = subprocess.run(['pwsh', '-NoProfile', '-NonInteractive', '-File', str(runner), '-Folder', str(tmp_path)],
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr


def test_shipped_examples_are_valid_and_synthetic():
    for path in (ROOT / 'config').glob('*.example.json'):
        json.loads(path.read_text(encoding='utf-8'))
    rows = list(csv.DictReader((ROOT / 'examples/contacts.example.csv').open(encoding='utf-8')))
    assert rows and all('SYNTHETIC' in row['company'] for row in rows)
    assert all(row['email'].rsplit('@', 1)[1].endswith(('.example.com', '.example.net', '.example.org')) for row in rows)
    desktop = raster.validate_svg((ROOT / 'examples/mockup-desktop.example.svg').read_bytes())[1]
    mobile = raster.validate_svg((ROOT / 'examples/mockup-mobile.example.svg').read_bytes())[1]
    assert desktop[0] > mobile[0]
    draft = json.loads((ROOT / 'examples/draft.example.json').read_text(encoding='utf-8'))
    assert set(draft) == {'version', 'source_spec', 'email', 'signature'}


def test_config_templates_are_accepted_by_the_commands_that_read_them(db, tmp_path):
    """Once its REPLACE values are filled in, each config template passes the same checks as its command."""
    from app import campaigns, mailer, materialization
    from synthetic_identity import SENDER
    def template(name):
        return json.loads((ROOT / 'config' / f'{name}.example.json').read_text(encoding='utf-8'))
    sender = template('sender')
    sender.update(from_email=SENDER, postal_address='1 Synthetic Way, Testville',
                  signature={**sender['signature'], 'path': 'data/email-signature/signature.png', 'sha256': '0' * 64})
    campaign = template('campaign')
    campaign.update(campaign='synthetic-campaign', reviewer='Synthetic operator', evidence='Synthetic targeting record')
    assert not [c for c in (sender, campaign, template('mailer')) if 'REPLACE' in json.dumps(c)]
    assert materialization._sender_config(sender)[1] == []
    campaigns.create_campaign(db, **campaign, root=tmp_path)
    assert campaigns.normalize_targets(campaign['target_countries'])
    assert mailer.create(template('mailer'), tmp_path)['paused']
