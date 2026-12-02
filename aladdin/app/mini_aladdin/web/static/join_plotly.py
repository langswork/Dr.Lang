from pathlib import Path
parts = sorted(Path('.').glob('plotly.part.*'))
if parts:
    Path('plotly.min.js').write_bytes(b''.join(p.read_bytes() for p in parts))
