"""Batch CLI: explicit output directory, immutable inputs, resumable manifests."""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
from uuid import uuid4
import warnings

import nibabel as nib
import numpy as np

from .core import CONTRACT_VERSION, TARGET_AXCODES, StandardizationError, describe_transform, head_to_foot_order, sha256_file, standardize_nifti, verify_same_grid
from .dicom import dicom_layout, identify_dicom, standardize_dicom, enrich_source_slices


def _json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f'.{path.name}.{uuid4().hex}.pending')
    try:
        with temporary.open('w', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.flush(); os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _nifti(path):
    return path.name.lower().endswith(('.nii', '.nii.gz'))


def _sidecar(path):
    return path.with_name(path.name + '.json')


def _fingerprint(paths):
    rows = [{'path':str(path), 'sha256':sha256_file(path)} for path in sorted(paths)]
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()


def _complete(path, source_hash):
    sidecar = _sidecar(path)
    if not path.is_file() or not sidecar.is_file():
        return False
    try:
        metadata = json.loads(sidecar.read_text(encoding='utf-8'))
        return metadata.get('contract_version') == CONTRACT_VERSION and metadata.get('source_sha256') == source_hash and metadata.get('output_sha256') == sha256_file(path)
    except (ValueError, OSError):
        return False


def _refresh_order(path: Path, metadata: dict) -> bool:
    """Upgrade an already verified output sidecar without rewriting pixels."""
    image = nib.load(path)
    transform = describe_transform(image)
    if transform['original_axcodes'] != list(TARGET_AXCODES) or transform['original_units'] != 'mm':
        raise StandardizationError('Completed output is not the canonical LPI/mm image recorded by its sidecar')
    order = head_to_foot_order(image.shape, image.affine, axis=2)
    if order['reverse']:
        raise StandardizationError('Completed output slice order does not descend along patient Z')
    changed = metadata.get('head_to_foot') != order
    metadata['head_to_foot'] = order
    return changed


def discover(source: Path):
    paths = [source] if source.is_file() else sorted(path for path in source.rglob('*') if path.is_file() and not path.is_symlink())
    nifti, groups, failures = [], defaultdict(list), []
    for path in paths:
        if _nifti(path):
            nifti.append(path)
            continue
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            ds = identify_dicom(path)
        if ds is not None:
            groups[(str(ds.StudyInstanceUID), str(ds.SeriesInstanceUID))].append(path)
        elif path.suffix.lower() in ('.dcm', '.ima'):
            failures.append({'source':str(path), 'status':'failed', 'error':'DICOM header is invalid or not a scalar image'})
    return nifti, groups, failures


def build_parser():
    parser = argparse.ArgumentParser(description='生成 LPI / 毫米标准 NIfTI；原始文件保持不动。')
    parser.add_argument('input', type=Path, help='DICOM/NIfTI 文件或递归扫描的目录')
    parser.add_argument('output', type=Path, help='单独输出目录，不能位于输入目录内')
    parser.add_argument('--dry-run', action='store_true', help='只检查头部/空间并写报告，不生成影像')
    parser.add_argument('--overwrite-derived', action='store_true', help='允许重建输出目录已有派生文件；绝不覆盖输入文件')
    parser.add_argument('--mask-for', type=Path, help='输入为单个 NIfTI mask 时，先验证它与这个原始影像同网格')
    return parser


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    args = build_parser().parse_args(argv)
    source, output = args.input.resolve(), args.output.resolve()
    if not source.exists():
        print('输入路径不存在', file=sys.stderr); return 2
    source_root = source if source.is_dir() else source.parent
    if output == source_root or output.is_relative_to(source_root) or source_root.is_relative_to(output):
        print('输入和输出目录必须独立，不能互相包含', file=sys.stderr); return 2
    if args.mask_for and (not source.is_file() or not _nifti(source)):
        print('--mask-for 仅用于单个 NIfTI mask', file=sys.stderr); return 2
    output.mkdir(parents=True, exist_ok=True)
    report = {'contract_version':CONTRACT_VERSION, 'started_at':datetime.now(timezone.utc).isoformat(),
        'input':str(source), 'output':str(output), 'dry_run':args.dry_run, 'items':[]}
    report_path = output/'batch-report.json'
    try:
        niftis, groups, errors = discover(source)
        report['items'].extend(errors)
        tasks = [('nifti', [path], output/'nifti'/path.relative_to(source_root).parent/(path.name.removesuffix('.gz').removesuffix('.nii')+'.nii.gz')) for path in niftis]
        for (study, series), paths in sorted(groups.items()):
            # Hash UID strings for portable, short names; full UIDs stay in JSON.
            key = hashlib.sha256((study+'|'+series).encode()).hexdigest()[:20]
            tasks.append(('dicom', paths, output/'dicom'/f'series-{key}.nii.gz'))
        if not tasks and not errors:
            raise StandardizationError('没有发现 DICOM 或 .nii/.nii.gz 文件')
        for number, (kind, paths, target) in enumerate(tasks, 1):
            item = {'source_format':kind, 'source':str(paths[0]) if kind=='nifti' else [str(p) for p in paths], 'output':str(target)}
            try:
                if kind == 'nifti':
                    image = nib.load(paths[0])
                    transform = describe_transform(image)
                    if args.mask_for:
                        verify_same_grid(image, nib.load(args.mask_for.resolve()))
                        values = np.asanyarray(image.dataobj)
                        if not np.isfinite(values).all() or np.any(values < 0) or not np.equal(values, np.round(values)).all():
                            raise StandardizationError('Mask 必须是非负整数标签')
                else:
                    volumes, _ = dicom_layout(paths)
                    transform = {'volume_count':len(volumes), 'slice_count':len(volumes[0][0])}
                if args.dry_run:
                    item.update(status='validated', geometry=transform)
                else:
                    fingerprint = sha256_file(paths[0]) if kind == 'nifti' else _fingerprint(paths)
                    if _complete(target, fingerprint):
                        metadata = json.loads(_sidecar(target).read_text(encoding='utf-8'))
                        refreshed = _refresh_order(target, metadata)
                        if kind == 'dicom':
                            refreshed = enrich_source_slices(metadata, [frame.header for frames, _ in volumes for frame in frames]) or refreshed
                        if refreshed:
                            _json(_sidecar(target), metadata)
                        item.update(status='skipped', metadata_updated=refreshed,
                            reason='已补齐头脚层序或原始层号；影像哈希一致' if refreshed else '已处理且输入/输出哈希一致')
                    else:
                        metadata = (standardize_nifti(paths[0], target, overwrite=args.overwrite_derived) if kind == 'nifti'
                            else standardize_dicom(paths, target, overwrite=args.overwrite_derived))
                        _json(_sidecar(target), metadata)
                        item.update(status='converted', shape=metadata['standard_shape'], output_sha256=metadata['output_sha256'])
            except Exception as error:
                item.update(status='failed', error=f'{type(error).__name__}: {error}')
            report['items'].append(item)
            _json(report_path, report)
            print(json.dumps({'item':number, 'total':len(tasks), 'status':item['status'], 'output':str(target),
                **({'error':item['error']} if 'error' in item else {})}, ensure_ascii=False), flush=True)
    except KeyboardInterrupt:
        report['canceled'] = True
        _json(report_path, report)
        print('已取消；原始文件与已完成文件保留。可用同一命令继续。', file=sys.stderr)
        return 130
    except Exception as error:
        report['error'] = f'{type(error).__name__}: {error}'
        _json(report_path, report)
        print(report['error'], file=sys.stderr); return 2
    report['finished_at'] = datetime.now(timezone.utc).isoformat()
    report['summary'] = {status:sum(item['status']==status for item in report['items']) for status in ('converted','skipped','validated','failed')}
    _json(report_path, report)
    print(json.dumps({'report':str(report_path), **report['summary']}, ensure_ascii=False))
    return 1 if report['summary']['failed'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
