"""Compare a source schedule with proposed or exported replacement jobs before accepting a migration."""
import argparse
import json
import os
import tempfile
from copy import deepcopy
from pathlib import Path


def jobs(document, *, allow_incomplete=False):
    if not isinstance(document, dict) or not isinstance(document.get("jobs"), list):
        raise ValueError("expected a jobs list")
    indexed = {}
    for job in document["jobs"]:
        if not isinstance(job, dict) or not isinstance(job.get("id"), str) or not job["id"].strip():
            raise ValueError("each job needs a stable id")
        if job["id"] in indexed:
            raise ValueError("duplicate job id " + job["id"])
        if not allow_incomplete and not all(isinstance(job.get(k), str) and job[k].strip() for k in ("frequency", "at", "timezone")):
            raise ValueError("job requires frequency, at and timezone: " + job["id"])
        enabled = job.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean")
        indexed[job["id"]] = dict(job, enabled=enabled)
    return indexed


def differences(expected, actual):
    required = jobs(expected)
    if not required:
        raise ValueError("source schedule must have at least one job")
    delivered = jobs(actual)
    errors = ["unexpected job " + key for key in sorted(delivered.keys() - required.keys())]
    errors.extend("unexpected document field " + key for key in sorted(actual.keys() - expected.keys()))
    for field, value in expected.items():
        if field != "jobs" and (field not in actual or json.dumps(actual[field], sort_keys=True) != json.dumps(value, sort_keys=True)):
            errors.append("source document field differs: " + field)
    for job_id, job in required.items():
        if job_id not in delivered:
            errors.append("missing job " + job_id)
            continue
        if not delivered[job_id]["enabled"] and not job["enabled"]:
            errors.append(job_id + ": required job is disabled")
        errors.extend(f"{job_id}: unexpected field {key}" for key in sorted(delivered[job_id].keys() - job.keys()))
        for key, value in job.items():
            candidate = delivered[job_id]
            if key not in candidate or json.dumps(candidate[key], sort_keys=True) != json.dumps(value, sort_keys=True):
                errors.append(f"{job_id}: {key} differs from the source")
    return errors


def preserve_annotations(source, replacement):
    """Carry explicitly named metadata objects through without weakening job checks."""
    effective = deepcopy(source)

    def merge_annotations(required, observed):
        if "metadata" not in observed:
            return
        extra = observed["metadata"]
        baseline = required.get("metadata", {})
        if not isinstance(extra, dict) or not isinstance(baseline, dict):
            raise ValueError("metadata must be an object when preserving annotations")

        def combine(old, new):
            result = deepcopy(old)
            for key, value in new.items():
                if key in result and isinstance(result[key], dict) and isinstance(value, dict):
                    result[key] = combine(result[key], value)
                else:
                    result[key] = deepcopy(value)
            return result

        required["metadata"] = combine(extra, baseline)

    merge_annotations(effective, replacement)
    by_id = jobs(replacement, allow_incomplete=True)
    for job in effective["jobs"]:
        if job["id"] in by_id:
            merge_annotations(job, by_id[job["id"]])
    return effective


def repair(source, replacement):
    """Restore known obligations while refusing to discard unrecognized data."""
    required = jobs(source)
    proposed = jobs(replacement, allow_incomplete=True)
    unknown_jobs = proposed.keys() - required.keys()
    if unknown_jobs:
        raise ValueError("cannot remove unexpected jobs: " + ", ".join(sorted(unknown_jobs)))

    def reject_unknown(expected, observed, path):
        if isinstance(observed, dict):
            if not isinstance(expected, dict):
                raise ValueError("cannot discard object at " + path)
            for key, value in observed.items():
                if key not in expected:
                    raise ValueError("cannot remove unexpected field " + path + "." + key)
                reject_unknown(expected[key], value, path + "." + key)
        elif isinstance(observed, list) and json.dumps(observed, sort_keys=True) != json.dumps(expected, sort_keys=True):
            raise ValueError("cannot replace an unreviewed list at " + path)

    reject_unknown({k: v for k, v in source.items() if k != "jobs"},
                   {k: v for k, v in replacement.items() if k != "jobs"}, "document")
    for key, value in proposed.items():
        reject_unknown(required[key], value, key)
    candidate = deepcopy(source)
    errors = differences(source, candidate)
    if errors:
        raise ValueError("invalid repair: " + ", ".join(errors))
    return candidate


def publish(candidate, output, inputs):
    if output.is_symlink() or any(output.resolve() == p.resolve() for p in inputs):
        raise ValueError("repair destination must be separate from both inputs")
    data = (json.dumps(candidate, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    stream = tempfile.NamedTemporaryFile(dir=output.parent, delete=False)
    staged = Path(stream.name)
    try:
        with stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(staged, output)
        except FileExistsError:
            if any(output.samefile(p) for p in inputs) or output.read_bytes() != data:
                raise ValueError("repair destination already exists with other content or aliases an input")
    finally:
        staged.unlink()


def read_schedule(path):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON field: " + key)
            result[key] = value
        return result
    return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("replacement", type=Path)
    parser.add_argument("--repair-to", type=Path, help="write a verified separate schedule export")
    parser.add_argument("--preserve-metadata", action="store_true",
                        help="permit additional annotations inside metadata objects")
    args = parser.parse_args()
    try:
        source = read_schedule(args.source)
        proposed = read_schedule(args.replacement)
        jobs(source)
        jobs(proposed, allow_incomplete=bool(args.repair_to))
        if args.preserve_metadata:
            source = preserve_annotations(source, proposed)
        if args.repair_to:
            proposed = repair(source, proposed)
            publish(proposed, args.repair_to, [args.source, args.replacement])
            proposed = read_schedule(args.repair_to)
        errors = differences(source, proposed)
    except (OSError, ValueError) as exc:
        errors = [str(exc)]
    print(json.dumps({"source_obligations_met": not errors, "errors": errors}))
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())