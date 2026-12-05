"""Offline command line interface."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from .audit import audit
from .store import connect, encode, init, show, submit


def parser():
    root = argparse.ArgumentParser(description='人工冰场离线实绩簿')
    root.add_argument('--db', help='SQLite 路径')
    top = root.add_subparsers(dest='domain', required=True)
    for command in ('init', 'audit'):
        top.add_parser(command)
    for domain in ('cooling', 'ice', 'air', 'thermometer'):
        branch = top.add_parser(domain).add_subparsers(dest='verb', required=True)
        for verb in ('register', 'execute'):
            branch.add_parser(verb).add_argument('--input', required=True)
        branch.add_parser('show').add_argument('--target')
    top.add_parser('handover').add_argument('--input', required=True)
    top.add_parser('handover-status').add_argument('--target', required=True)
    top.add_parser('demo').add_argument('--case', choices=('all','cold','door','interrupt','cooling','ice','air'), default='all')
    return root


def dispatch(args, path):
    with closing(connect(path)) as db:
        init(db)
        if args.domain == 'init':
            return dict(code='OK', status=0)
        if args.domain == 'audit':
            return audit(db)
        if args.domain == 'demo':
            from .fixtures import demo
            return demo(db, args.case)
        if args.domain == 'handover-status':
            from .handover import query
            return query(db, args.target)
        verb = getattr(args, 'verb', 'execute')
        if verb == 'show':
            return show(db, args.domain, args.target)
        text = Path(args.input).read_text(encoding='utf-8')
        return submit(db, args.domain, verb, json.loads(text))


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.db:
            result = dispatch(args, args.db)
        elif args.domain == 'demo':
            with TemporaryDirectory(prefix='rink-') as directory:
                result = dispatch(args, str(Path(directory) / 'demo.sqlite'))
        else:
            result = dict(code='DB_REQUIRED', status=2)
    except sqlite3.Error as error:
        result = dict(code='STORAGE_RETRY', status=3, detail=str(error))
    except (ValueError, OSError) as error:
        result = dict(code='INVALID_INPUT', status=2, detail=str(error))
    print(encode(result))
    return result['status']


if __name__ == '__main__':
    raise SystemExit(main())
