#!/usr/bin/env python3
"""Observe Codex's review lifecycle; never start a review or execute PR code."""
import copy
import datetime
import hashlib
import json
import os
import re
import subprocess
import time
import urllib.request
import urllib.error

BOT_ID = 199175422
DEVIN_BOT_ID = 158243242
CODEX_APP_ID = 1144995
ACTIONS_APP_ID = 15368
LEGACY_CHECK = "codex-cloud-review"
EVIDENCE_CHECK = "codex-review-evidence"
FEEDBACK_CHECK = "codex-review-feedback-event"
INTERVAL = 30
TIMEOUT = 1200
RERUN_TIMEOUT = 1800
MARKER = "<!-- codex-pull-request-review-summary -->"
DECISION_PREFIX = "Codex review:"


def bot(value):
    # Reactions can report type="User" for the same immutable Codex bot ID.
    return (value.get("user") or {}).get("id") == BOT_ID


def trusted(value):
    return bot(value) and (value.get("performed_via_github_app") or {}).get("id") == CODEX_APP_ID


def has_devin_disposition(proof):
    return any(reply["author"] == DEVIN_BOT_ID for reply in proof.get("replies", []))


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def review_evidence(value):
    fields = ("id", "body", "created_at", "updated_at", "submitted_at", "state",
              "commit_id", "original_commit_id", "in_reply_to_id", "pull_request_review_id",
              "path", "line", "original_line", "start_line", "original_start_line",
              "side", "start_side", "diff_hunk", "subject_type")
    return {**{field: value.get(field) for field in fields},
            "user": {"id": (value.get("user") or {}).get("id")},
            "performed_via_github_app": {"id": (value.get("performed_via_github_app") or {}).get("id")}}


def remapped_replies(inventory, dispositions, head, carried):
    source = carried["source_head"]
    previous = copy.deepcopy(inventory)
    replies = []
    for item in previous:
        key = item["key"]
        decision = dispositions[key]
        row = {"finding": key, "id": decision["id"], "author": decision["author"], "digest": decision["digest"]}
        replies.append(row)
        if "root" not in item:
            continue
        root = item["root"]
        thread = [root, *item["replies"]]
        if not any(comment["commit_id"] == head for comment in thread):
            continue
        anchor = ("original_commit_id", "path", "diff_hunk", "original_line", "line", "side")
        if not (re.fullmatch(r"[0-9a-f]{40}", root["original_commit_id"] or "")
                and all(root[field] for field in anchor)
                and all(comment["commit_id"] == head and all(comment[k] == root[k] for k in anchor)
                        for comment in thread)):
            return None
        for comment in thread:
            comment["commit_id"] = source
        matches = [reply for reply in item["replies"] if reply["id"] == decision["id"]]
        if len(matches) != 1:
            return None
        row["digest"] = digest(matches[0])
    proof = carried["proof"]
    if digest(previous) != carried["inventory_digest"] or replies != proof.get("replies"):
        return None
    return [row | {"digest": dispositions[row["finding"]]["digest"]} for row in replies]


def base_identity(pr):
    return {"ref": pr["base"]["ref"], "sha": pr["base"]["sha"]}


def compute_patch_id(diff_data):
    if isinstance(diff_data, str):
        raw = diff_data.encode("utf-8")
    elif isinstance(diff_data, (bytes, bytearray)):
        raw = bytes(diff_data)
    else:
        return None
    if not raw.strip():
        return None
    proc = subprocess.run(
        ["git", "patch-id", "--verbatim"],
        input=raw,
        capture_output=True,
        timeout=20,
    )
    if proc.returncode != 0:
        return None
    first = proc.stdout.decode("utf-8", errors="replace").strip().splitlines()
    if not first:
        return None
    parts = first[0].split()
    if not parts or not re.fullmatch(r"[0-9a-f]{40}", parts[0]):
        return None
    return parts[0]


def base_compatible(expected_base, current_base, expected_patch_id=None, current_patch_id=None):
    if not isinstance(expected_base, dict) or not isinstance(current_base, dict):
        return False
    if expected_base.get("ref") == current_base.get("ref"):
        return True
    return bool(expected_patch_id and current_patch_id and expected_patch_id == current_patch_id)


def timestamp(value):
    if not isinstance(value, str) or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", value):
        raise ValueError("Missing or malformed evidence timestamp")
    return datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


FINDING_REVIEW_WRAPPER = """<!-- codex-review-receipt:v1 -->


### 💡 Codex Review

Here are some automated review suggestions for this pull request.

**Reviewed commit:** `{commit}`


<details> <summary>ℹ️ About Codex in GitHub</summary>
<br/>

[Your team has set up Codex to review pull requests in this repo](https://chatgpt.com/codex/cloud/settings/general). Reviews are triggered when you
- Open a pull request for review
- Mark a draft as ready
- Comment "@codex review".

If Codex has suggestions, it will comment; otherwise it will react with 👍.




Codex can also answer questions or update the PR. Try commenting "@codex address that feedback".

</details>"""


def is_finding_review_wrapper(body):
    normalized = re.sub(r"(\*\*Reviewed commit:\*\* `)[0-9a-f]{7,40}(`)", r"\1{commit}\2", body)
    normalized = re.sub(r"\s*<!-- codex-review-turn:[0-9a-f]{16,128}:findings -->\s*\Z", "", normalized)
    return normalized.split() == FINDING_REVIEW_WRAPPER.split()


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate structured review field")
        result[key] = value
    return result



def decision_targets(body, root=None):
    if not body.startswith(DECISION_PREFIX):
        return set()
    if root is not None:
        return {"inline:" + str(root)}
    targets = re.findall(r"^Finding: ((?:issue|review):[1-9][0-9]*)$", body, re.MULTILINE)
    return set(targets)


def parse_decision(body):
    lines = body.splitlines()
    outcomes = {"Codex review: fixed": "fixed", "Codex review: won't-fix": "wont_fix",
                "Codex review: wont-fix": "wont_fix"}
    if not lines or lines[0] not in outcomes:
        raise ValueError("Unknown disposition")
    fields, current = {}, None
    for line in lines[1:]:
        match = re.fullmatch(r"(Head|Base|Finding|Reason|Evidence):\s*(.*)", line)
        if match:
            current, value = match.groups()
            if current in fields:
                raise ValueError("Duplicate disposition field")
            fields[current] = value
        elif not line.strip():
            continue
        elif current in ("Reason", "Evidence"):
            fields[current] += "\n" + line
        else:
            raise ValueError("Unknown disposition field")
    if (not {"Head", "Reason", "Evidence"}.issubset(fields)
            or any(not fields[key].strip() for key in ("Reason", "Evidence"))
            or not re.fullmatch(r"[0-9a-f]{40}", fields["Head"])):
        raise ValueError("Incomplete disposition")
    if "Base" in fields:
        base_value = fields["Base"].strip()
        if not base_value or not (re.fullmatch(r".+@[0-9a-f]{40}", base_value)
                                  or re.fullmatch(r"[^\s@]+", base_value)):
            raise ValueError("Malformed Base disposition field")
    return {"outcome": outcomes[lines[0]], **fields}


def valid_floors(floors):
    return isinstance(floors, dict) and all(
        isinstance(key, str) and re.fullmatch(r"(?:inline|issue|review):[1-9][0-9]*", key)
        and type(value) is int and value > 0 for key, value in floors.items()
    )


def advance_floors(state, additions):
    if not additions:
        return
    floors = state.setdefault("disposition_floors", {})
    for key, identifier in additions.items():
        floors[key] = max(floors.get(key, 0), identifier)

class StructuredEvidenceError(ValueError):
    """The supported structured verdict is unavailable or malformed."""


def structured_review(summary, head):
    body = summary.get("body", "")
    if "codex-review-state:" not in body:
        return None
    if type(summary.get("id")) is not int or summary["id"] <= 0:
        raise ValueError("Missing structured summary identity")
    markers = re.findall(r"<!-- codex-review-state:v1 (.*?) -->", body, re.DOTALL)
    if len(markers) != 1 or body.count("codex-review-state:") != 1:
        raise ValueError("Ambiguous or unsupported structured review marker")
    value = json.loads(markers[0], object_pairs_hook=unique_object)
    names = {"code_review", "security_review"}
    if not isinstance(value, dict) or set(value) != names:
        raise ValueError("Unknown structured review fields")
    fields = {"commit_sha", "has_any_findings", "has_unresolved_findings", "status"}
    statuses = {"completed", "running", "queued", "pending", "failed"}
    reviews = {}
    for kind in sorted(names):
        review = value[kind]
        if not isinstance(review, dict) or set(review) != fields:
            raise ValueError("Unknown structured review shape")
        if all(item is None for item in review.values()):
            if kind == "code_review":
                raise ValueError("Missing required structured review")
            continue
        unknown = (kind == "code_review" and review["status"] == "completed"
                   and review["has_any_findings"] is None and review["has_unresolved_findings"] is None)
        if (not isinstance(review["commit_sha"], str)
                or not re.fullmatch(r"[0-9a-f]{40}", review["commit_sha"])
                or not isinstance(review["status"], str) or review["status"] not in statuses
                or any(type(review[field]) is not bool and not (
                    review[field] is None and (review["status"] != "completed" or unknown))
                       for field in ("has_any_findings", "has_unresolved_findings"))
                or (review["has_unresolved_findings"] is True and review["has_any_findings"] is False)):
            raise ValueError("Contradictory or invalid structured review")
        reviews[kind] = review
    completed = all(review["status"] == "completed" for review in reviews.values())
    unknown = any(review[field] is None for review in reviews.values()
                  for field in ("has_any_findings", "has_unresolved_findings"))
    has_findings = any(review["has_any_findings"] is True for review in reviews.values())
    unresolved = any(review["has_unresolved_findings"] is True for review in reviews.values())
    return {"comment_id": summary["id"], "reviews": reviews,
            "digest": digest([summary["id"], reviews]),
            "current_head": all(review["commit_sha"] == head for review in reviews.values()),
            "completed": completed, "failed": any(review["status"] == "failed" for review in reviews.values()),
            "unresolved": unresolved, "unknown_findings": unknown, "has_findings": has_findings,
            "clean": completed and not unknown and not has_findings and not unresolved}


def initialize(snapshot, now):
    state = {"version": 1, "head": snapshot["head"], "base": snapshot["base"], "started": now,
             "candidate": None, "candidate_at": None}
    if snapshot.get("patch_id"):
        state["patch_id"] = snapshot["patch_id"]
    return state


def observe(state, snapshot, now):
    state.pop("proof", None)
    if snapshot["head"] != state["head"]:
        return "stale", "PR head changed; this observation cannot pass the new head"
    if not base_compatible(state["base"], snapshot["base"],
                           state.get("patch_id"), snapshot.get("patch_id")):
        return "stale", "PR base changed; previous evidence cannot approve this diff"
    if snapshot.get("patch_id") and not state.get("patch_id"):
        state["patch_id"] = snapshot["patch_id"]
    if now - state["started"] >= TIMEOUT:
        return "failure", "Timed out without unambiguous current-head acceptance"
    structured = snapshot.get("structured")
    if structured is not None:
        state["evidence"] = {"expected_sha": state["head"], "comment_id": structured["comment_id"],
                             "reviews": structured["reviews"], "observed_at": now}
    else:
        state.pop("evidence", None)
    if (structured and structured["current_head"] and not structured["completed"]):
        active = structured["digest"]
        if state.get("review_active") != active:
            state["review_since"] = now
            state["review_active"] = active
    elif structured and structured["current_head"] and structured["completed"]:
        state.pop("review_active", None)
    if "manual_since" in state:
        state["review_since"] = max(state.get("review_since", float("-inf")), state.pop("manual_since"))
    carried = snapshot.get("carried")
    reviews_map = (structured or {}).get("reviews") or {}
    watched_heads = {state["head"]}
    if carried:
        watched_heads.add(carried["source_head"])
        watched_heads.update(carried.get("equivalent_heads") or ())
        if isinstance(carried.get("proof"), dict) and carried["proof"].get("origin_head"):
            watched_heads.add(carried["proof"]["origin_head"])
    any_current_head_failed = any(
        isinstance(r, dict) and r.get("commit_sha") == state["head"] and r.get("status") == "failed"
        for r in reviews_map.values()
    )
    source_heads = watched_heads - {state["head"]}
    source_review_restarted = any(
        isinstance(r, dict) and r.get("commit_sha") in source_heads
        and r.get("status") != "completed"
        for r in reviews_map.values()
    )
    any_current_head_findings = any(
        isinstance(r, dict) and r.get("commit_sha") == state["head"] and r.get("status") == "completed"
        and (r.get("has_any_findings") is True or r.get("has_any_findings") is None
             or r.get("has_unresolved_findings") is None)
        for r in reviews_map.values()
    )
    any_source_head_unknown = any(
        isinstance(r, dict) and r.get("commit_sha") in watched_heads and r.get("status") == "completed"
        and (r.get("has_any_findings") is None or r.get("has_unresolved_findings") is None)
        for r in reviews_map.values()
    )
    any_source_head_findings = any(
        isinstance(r, dict) and r.get("commit_sha") in watched_heads and r.get("status") == "completed"
        and (r.get("has_any_findings") is True or r.get("has_any_findings") is None
             or r.get("has_unresolved_findings") is None)
        for r in reviews_map.values()
    )
    carried_usable = bool(
        carried and carried.get("patch_id") and carried["patch_id"] == snapshot.get("patch_id")
        and not snapshot.get("unresolved_threads", False)
        and not snapshot["failed"]
        and not any_current_head_failed and not source_review_restarted
        and not any_source_head_unknown
        and not any_current_head_findings
        and not (structured and structured["current_head"] and structured["failed"])
        and not (structured and structured["current_head"] and structured["completed"]
                 and (structured["has_findings"] or structured["unknown_findings"]))
    )
    # Codex writes has_unresolved_findings only when a review completes, so resolving the
    # threads afterwards never clears it. Verified dispositions rely on live thread state instead.
    current_head_finished = bool(structured and structured["current_head"] and structured["completed"]
                                 and not structured["unknown_findings"]
                                 and not structured["failed"] and snapshot["completed"] and not snapshot["failed"]
                                 and snapshot.get("review_completed", snapshot["completed"])
                                 and not snapshot.get("unresolved_threads", False))
    pending_dispositions = bool(
        carried_usable and carried.get("conclusion") != "success"
        and carried.get("proof") is None and carried.get("inventory_digest") is None
        and structured and not structured["current_head"]
        and structured["completed"] and not structured["unknown_findings"]
        and not structured["failed"]
        and all(review["commit_sha"] == carried["source_head"] for review in structured["reviews"].values())
    )
    review_finished = current_head_finished or pending_dispositions
    lifecycle_valid = current_head_finished and not structured["unresolved"]
    findings = (list(snapshot.get("findings", []))
                + [review["id"] for review in snapshot.get("review_findings", [])]
                + [item["key"] for item in snapshot.get("inventory", [])])
    proof = None
    if lifecycle_valid and structured["clean"] and not findings:
        proof = {"kind": "clean_codex", "digest": structured["digest"]}
    dispositions = snapshot.get("dispositions", {})
    if carried:
        advance_floors(state, carried.get("disposition_floors"))
    advance_floors(state, {key: value["id"] for key, value in dispositions.items()})
    keys = {item["key"] for item in snapshot.get("inventory", [])}
    verified = bool(keys) and keys == set(dispositions) and all(
        value["valid"] and value["id"] == state["disposition_floors"].get(key)
        and state.get("review_since", float("-inf")) < value["created"] <= now
        for key, value in dispositions.items())
    if proof is None and review_finished and verified:
        replies = [{"finding": key, "id": dispositions[key]["id"],
                    "author": dispositions[key]["author"], "digest": dispositions[key]["digest"]}
                   for key in sorted(dispositions)]
        proof = {"kind": "verified_dispositions", "replies": replies, "digest": digest(replies)}
        if pending_dispositions:
            proof["carried_from"] = carried["source_head"]
            proof["patch_id"] = carried["patch_id"]
    if (proof is None and carried_usable and carried.get("conclusion") == "success"
            and isinstance(carried.get("proof"), dict)
            and isinstance(carried["proof"].get("digest"), str) and carried["proof"]["digest"]
            and carried.get("inventory_digest")
            and (snapshot.get("inventory_digest") == carried["inventory_digest"] or carried.get("remapped_replies"))):
        prior_proof = copy.deepcopy(carried["proof"])
        if carried.get("remapped_replies"):
            replies = carried["remapped_replies"]
            prior_proof.update(replies=replies, digest=digest(replies))
        if prior_proof.get("kind") == "clean_codex" and not findings and not any_source_head_findings:
            origin = prior_proof.get("origin_head") or prior_proof.get("carried_from") or carried["source_head"]
            proof = prior_proof | {"carried_from": carried["source_head"], "origin_head": origin, "patch_id": carried["patch_id"]}
        elif (prior_proof.get("kind") == "verified_dispositions"
              and bool(keys) and carried.get("dispositions_preserved") is True
              and all(key in dispositions
                      and dispositions[key]["id"] == state["disposition_floors"].get(key)
                      for key in keys)):
            origin = prior_proof.get("origin_head") or prior_proof.get("carried_from") or carried["source_head"]
            proof = prior_proof | {"carried_from": carried["source_head"], "origin_head": origin, "patch_id": carried["patch_id"]}
    if proof is None:
        state["candidate"] = state["candidate_at"] = None
        reason = "Review result unavailable; waiting for explicit current-head structured metadata"
        if structured and not structured["current_head"]:
            reason = "Waiting for structured review of the expected head"
        elif structured and not structured["completed"]:
            reason = "Codex review in progress; acceptance is pending"
        elif structured and structured["unknown_findings"]:
            reason = "Completed review has unknown finding flags; explicit structured results are required"
        elif findings or (structured and structured["has_findings"]):
            reason = "Codex findings remain; waiting for verified feedback handling"
        if dispositions and not verified and review_finished:
            reason = "Every finding needs a valid current fixed or won’t-fix decision"
        if any_current_head_failed or (structured and structured["current_head"] and structured["failed"]) or snapshot["failed"]:
            return "failure", "Codex review failed; no automatic retry is requested"
        return "pending", reason
    evidence = [snapshot["head"], proof,
                snapshot.get("review_digest"), snapshot.get("inventory_digest")]
    candidate = digest(evidence)
    state["proof"] = proof
    if snapshot.get("inventory_digest") is not None:
        state["inventory_digest"] = snapshot["inventory_digest"]
    if state["candidate"] != candidate:
        state["candidate"], state["candidate_at"] = candidate, now
        return "pending", "Acceptance proof observed; confirming again after 30 seconds"
    if now - state["candidate_at"] < INTERVAL:
        return "pending", "Waiting for the second stable observation"
    if proof.get("carried_from"):
        return "success", ("Clean Codex approval carried forward across patch-equivalent rebase"
                           if proof["kind"] == "clean_codex"
                           else "Verified feedback handling carried forward across patch-equivalent rebase")
    if has_devin_disposition(proof):
        return "success", "Verified feedback handling includes Devin dispositions"
    return "success", ("Clean Codex approval confirmed on current head" if proof["kind"] == "clean_codex"
                       else "Feedback handling verified by maintainer attestation")


class APIBlocked(RuntimeError):
    """Stop this run on denied/rate-limited requests; never retry in a tight loop."""


class GitHub:
    def __init__(self, token, repo):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            raise ValueError("Invalid repository")
        self.token, self.repo = token, repo
        self.cache = {}
        self.text_cache = {}

    def call_text(self, path, accept="application/vnd.github.v3.diff"):
        cache_key = (path, accept)
        req = urllib.request.Request("https://api.github.com/" + path, method="GET",
                                     headers={"Authorization": "Bearer " + self.token,
                                              "Accept": accept,
                                              "X-GitHub-Api-Version": "2022-11-28"})
        cached = self.text_cache.get(cache_key)
        if cached:
            req.add_header("If-None-Match", cached[0])
        try:
            with urllib.request.urlopen(req, timeout=20) as response:
                raw = response.read()
                if response.headers.get("ETag"):
                    self.text_cache[cache_key] = (response.headers["ETag"], raw)
                return raw
        except urllib.error.HTTPError as error:
            if error.code == 304 and cached:
                return cached[1]
            if error.code in (403, 429):
                raise APIBlocked("GitHub denied or rate-limited this run; no retries") from None
            raise

    def pr_patch_id(self, base_sha, head_sha):
        if (not isinstance(base_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", base_sha)
                or not isinstance(head_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", head_sha)):
            return None
        try:
            compare = self.repo_call(f"compare/{base_sha}...{head_sha}")
        except APIBlocked:
            raise
        except Exception:
            return None
        if not isinstance(compare, dict):
            return None
        files = compare.get("files")
        if not isinstance(files, list) or not files or len(files) >= 300:
            return None
        binary_blobs = []
        for entry in files:
            if not isinstance(entry, dict):
                return None
            if "patch" not in entry and entry.get("status") != "removed":
                blob_sha = entry.get("sha")
                if not isinstance(blob_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", blob_sha):
                    return None
                binary_blobs.append([entry.get("filename"), entry.get("status"),
                                     entry.get("previous_filename"), blob_sha])
        try:
            diff_text = self.call_text(f"repos/{self.repo}/compare/{base_sha}...{head_sha}",
                                       "application/vnd.github.v3.diff")
        except APIBlocked:
            raise
        except Exception:
            return None
        pid = compute_patch_id(diff_text)
        if not pid:
            return None
        if binary_blobs:
            return f"v1:{pid}:{digest(sorted(binary_blobs))}"
        return f"v1:{pid}"

    def force_push_ancestors(self, number, head):
        owner, name = self.repo.split("/")
        query = """query($owner:String!,$name:String!,$number:Int!) {
          repository(owner:$owner,name:$name) { pullRequest(number:$number) {
            timelineItems(last:50, itemTypes:[HEAD_REF_FORCE_PUSHED_EVENT]) {
              nodes { ... on HeadRefForcePushedEvent { beforeCommit { oid } afterCommit { oid } } }
            }
          } }
        }"""
        try:
            response = self.call("graphql", {"query": query, "variables": {
                "owner": owner, "name": name, "number": number}})
        except APIBlocked:
            raise
        except Exception:
            return []
        if not isinstance(response, dict) or response.get("errors"):
            return []
        try:
            nodes = response["data"]["repository"]["pullRequest"]["timelineItems"]["nodes"]
        except (KeyError, TypeError):
            return []
        if not isinstance(nodes, list):
            return []
        ancestors = []
        by_after = {}
        for node in nodes:
            if not isinstance(node, dict):
                continue
            before = (node.get("beforeCommit") or {}).get("oid")
            after = (node.get("afterCommit") or {}).get("oid")
            if (isinstance(before, str) and re.fullmatch(r"[0-9a-f]{40}", before)
                    and isinstance(after, str) and re.fullmatch(r"[0-9a-f]{40}", after)):
                by_after[after] = before
        cursor = head
        seen = {head}
        while cursor in by_after:
            prev = by_after[cursor]
            if prev in seen:
                break
            seen.add(prev)
            ancestors.append(prev)
            cursor = prev
        return ancestors

    def carried_evidence(self, number, head, current_patch_id, structured, reviews):
        if not current_patch_id:
            return None
        candidates = []
        if structured and isinstance(structured.get("reviews"), dict):
            code_sha = (structured["reviews"].get("code_review") or {}).get("commit_sha")
            if isinstance(code_sha, str) and re.fullmatch(r"[0-9a-f]{40}", code_sha) and code_sha != head:
                candidates.append(code_sha)
        for sha in self.force_push_ancestors(number, head):
            if sha != head and sha not in candidates:
                candidates.append(sha)
        for review in sorted((r for r in reviews if bot(r)), key=lambda r: r.get("id", 0), reverse=True):
            sha = review.get("commit_id")
            if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha) and sha != head and sha not in candidates:
                candidates.append(sha)
        merged_floors = {"disposition_floors": {}}
        equivalent_heads = []
        accepted = None
        fallback = None
        for prev_head in candidates[:5]:
            external = f"codex-gate-v1:{self.repo}:{number}:{prev_head}"
            try:
                checks = self.pages(f"commits/{prev_head}/check-runs?filter=all", "check_runs")
            except APIBlocked:
                raise
            except Exception:
                continue
            owned = [c for c in checks
                     if c.get("name") == EVIDENCE_CHECK and c.get("head_sha") == prev_head
                     and (c.get("app") or {}).get("id") == ACTIONS_APP_ID
                     and c.get("external_id") == external]
            check = max(owned, key=lambda c: c["id"]) if owned else None
            saved = None
            if check is not None:
                try:
                    parsed = json.loads((check.get("output") or {}).get("text") or "", object_pairs_hook=unique_object)
                except (ValueError, TypeError):
                    parsed = None
                if (isinstance(parsed, dict) and type(parsed.get("version")) is int and parsed["version"] == 1
                        and parsed.get("head") == prev_head
                        and parsed.get("patch_id") == current_patch_id):
                    if not valid_floors(parsed.get("disposition_floors", {})):
                        return None
                    if check.get("conclusion") != "success" and any(c.get("conclusion") == "success" for c in owned):
                        return None
                    saved = parsed
                    if prev_head not in equivalent_heads:
                        equivalent_heads.append(prev_head)
                    advance_floors(merged_floors, saved.get("disposition_floors") or {})
            fb_ext = f"codex-feedback-v1:{self.repo}:{number}:{prev_head}"
            fb_legacy = f"codex-feedback-v1:{self.repo}:{number}:{prev_head}:"
            for fb in checks:
                ext = fb.get("external_id") or ""
                if (fb.get("name") != FEEDBACK_CHECK or fb.get("head_sha") != prev_head
                        or (fb.get("app") or {}).get("id") != ACTIONS_APP_ID
                        or (ext != fb_ext and not ext.startswith(fb_legacy))):
                    continue
                try:
                    fb_saved = json.loads((fb.get("output") or {}).get("text") or "", object_pairs_hook=unique_object)
                except (ValueError, TypeError):
                    return None
                if (fb.get("status") != "completed" or fb.get("conclusion") != "neutral"
                        or not isinstance(fb_saved, dict) or type(fb_saved.get("version")) is not int
                        or fb_saved["version"] != 1 or fb_saved.get("head") != prev_head
                        or not valid_floors(fb_saved.get("disposition_floors"))):
                    return None
                if saved is not None or fb_saved.get("patch_id") == current_patch_id:
                    if prev_head not in equivalent_heads:
                        equivalent_heads.append(prev_head)
                    advance_floors(merged_floors, fb_saved["disposition_floors"])
            if saved is None:
                continue
            entry = {
                "source_head": prev_head,
                "patch_id": current_patch_id,
                "conclusion": check.get("conclusion"),
                "proof": saved.get("proof"),
                "inventory_digest": saved.get("inventory_digest"),
                "review_digest": saved.get("review_digest"),
                "disposition_floors": {},
                "equivalent_heads": [],
            }
            proof_obj = saved.get("proof")
            if (accepted is None and check.get("conclusion") == "success"
                    and isinstance(proof_obj, dict)
                    and proof_obj.get("kind") in ("clean_codex", "verified_dispositions")):
                accepted = entry
            elif fallback is None:
                fallback = entry
        selected = accepted if accepted is not None else fallback
        if selected is not None:
            selected["disposition_floors"] = dict(merged_floors["disposition_floors"])
            selected["equivalent_heads"] = list(equivalent_heads)
        return selected

    def call(self, path, data=None, method=None):
        payload = None if data is None else json.dumps(data).encode()
        req = urllib.request.Request("https://api.github.com/" + path, data=payload,
                                     method=method or ("POST" if data is not None else "GET"),
                                     headers={"Authorization": "Bearer " + self.token,
                                              "Accept": "application/vnd.github+json",
                                              "X-GitHub-Api-Version": "2022-11-28"})
        cached = self.cache.get(path) if req.get_method() == "GET" else None
        if cached:
            req.add_header("If-None-Match", cached[0])
        try:
            with urllib.request.urlopen(req, timeout=20) as response:
                body = response.read()
                value = json.loads(body) if body else None
                if req.get_method() == "GET" and response.headers.get("ETag"):
                    self.cache[path] = (response.headers["ETag"], value)
                return copy.deepcopy(value)
        except urllib.error.HTTPError as error:
            if error.code == 304 and cached:
                return copy.deepcopy(cached[1])
            if error.code in (403, 429):
                raise APIBlocked("GitHub denied or rate-limited this run; no retries") from None
            raise

    def repo_call(self, path, data=None, method=None):
        return self.call("repos/" + self.repo + "/" + path, data, method)

    def pages(self, path, key=None):
        result = []
        for page in range(1, 101):
            sep = "&" if "?" in path else "?"
            values = self.repo_call(f"{path}{sep}per_page=100&page={page}")
            values = values[key] if key else values
            result.extend(values)
            if len(values) < 100:
                return result
        raise ValueError("Pagination limit reached; evidence is incomplete")

    def review_threads(self, number):
        owner, name = self.repo.split("/")
        query = """query($owner:String!,$name:String!,$number:Int!,$after:String) {
          repository(owner:$owner,name:$name) { pullRequest(number:$number) {
            reviewThreads(first:100,after:$after) {
              nodes { id isResolved comments(first:1) { nodes { databaseId } } }
              pageInfo { hasNextPage endCursor }
            }
          } }
        }"""
        roots, cursors, thread_ids = {}, set(), set()
        cursor = None
        for _ in range(100):
            response = self.call("graphql", {"query": query, "variables": {
                "owner": owner, "name": name, "number": number, "after": cursor}})
            if response.get("errors"):
                raise ValueError("GraphQL review thread evidence unavailable")
            connection = response["data"]["repository"]["pullRequest"]["reviewThreads"]
            nodes, page = connection["nodes"], connection["pageInfo"]
            if not isinstance(nodes, list) or type(page["hasNextPage"]) is not bool:
                raise ValueError("Malformed review thread page")
            for thread in nodes:
                comments = thread["comments"]["nodes"]
                if (not isinstance(thread["id"], str) or not thread["id"]
                        or thread["id"] in thread_ids or type(thread["isResolved"]) is not bool
                        or not isinstance(comments, list) or len(comments) != 1):
                    raise ValueError("Malformed review thread")
                identifier = comments[0]["databaseId"]
                if type(identifier) is not int or identifier <= 0 or identifier in roots:
                    raise ValueError("Ambiguous review thread root")
                thread_ids.add(thread["id"])
                roots[identifier] = thread["isResolved"]
            if not page["hasNextPage"]:
                return roots
            cursor = page["endCursor"]
            if not isinstance(cursor, str) or not cursor or cursor in cursors or not nodes:
                raise ValueError("Incomplete review thread pagination")
            cursors.add(cursor)
        raise ValueError("Review thread pagination limit reached")

    def review_updates(self, number):
        owner, name = self.repo.split("/")
        query = """query($owner:String!,$name:String!,$number:Int!,$after:String) {
          repository(owner:$owner,name:$name) { pullRequest(number:$number) {
            reviews(first:100,after:$after) {
              nodes { databaseId updatedAt }
              pageInfo { hasNextPage endCursor }
            }
          } }
        }"""
        updates, cursors = {}, set()
        cursor = None
        for _ in range(100):
            response = self.call("graphql", {"query": query, "variables": {
                "owner": owner, "name": name, "number": number, "after": cursor}})
            if response.get("errors"):
                raise ValueError("GraphQL review chronology unavailable")
            connection = response["data"]["repository"]["pullRequest"]["reviews"]
            nodes, page = connection["nodes"], connection["pageInfo"]
            if not isinstance(nodes, list) or type(page["hasNextPage"]) is not bool:
                raise ValueError("Malformed review chronology page")
            for review in nodes:
                identifier = review["databaseId"]
                if type(identifier) is not int or identifier <= 0 or identifier in updates:
                    raise ValueError("Ambiguous review chronology")
                timestamp(review.get("updatedAt"))
                updates[identifier] = review["updatedAt"]
            if not page["hasNextPage"]:
                return updates
            cursor = page["endCursor"]
            if not isinstance(cursor, str) or not cursor or cursor in cursors or not nodes:
                raise ValueError("Incomplete review chronology pagination")
            cursors.add(cursor)
        raise ValueError("Review chronology pagination limit reached")

    @staticmethod
    def authorized_devin(user):
        return (os.environ.get("CODEX_ALLOW_DEVIN_DISPOSITIONS") == "true"
                and isinstance(user, dict)
                and user.get("type") == "Bot" and type(user.get("id")) is int
                and user["id"] == DEVIN_BOT_ID and user.get("login") == "devin-ai-integration[bot]")

    def privileged(self, user):
        if self.authorized_devin(user):
            return True
        if (not isinstance(user, dict) or user.get("type") != "User"
                or type(user.get("id")) is not int or not isinstance(user.get("login"), str)
                or not re.fullmatch(r"[A-Za-z0-9-]+", user["login"])):
            return False
        try:
            result = self.repo_call("collaborators/" + user["login"] + "/permission")
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return False
            raise
        return ((result.get("user") or {}).get("id") == user["id"]
                and result.get("permission") in ("write", "maintain", "admin"))

    def disposition_unedited(self, comment):
        identifier = comment.get("node_id")
        if not isinstance(identifier, str) or not identifier:
            return False
        query = """query($id:ID!) {
          node(id:$id) {
            __typename id
            ... on PullRequestReviewComment {
              databaseId body createdAt lastEditedAt editor { __typename }
            }
            ... on IssueComment {
              databaseId body createdAt lastEditedAt editor { __typename }
            }
          }
        }"""
        response = self.call("graphql", {"query": query, "variables": {"id": identifier}})
        if not isinstance(response, dict) or response.get("errors"):
            raise ValueError("GraphQL disposition edit evidence unavailable")
        node = response["data"]["node"]
        expected = "PullRequestReviewComment" if comment.get("in_reply_to_id") else "IssueComment"
        return (isinstance(node, dict) and node.get("__typename") == expected
                and node.get("id") == identifier
                and type(node.get("databaseId")) is int and node["databaseId"] == comment["id"]
                and node.get("body") == comment["body"]
                and node.get("createdAt") == comment["created_at"]
                and "lastEditedAt" in node and node["lastEditedAt"] is None
                and "editor" in node and node["editor"] is None)

    def same_head_equivalent_base_refs(self, number, head, current_patch_id):
        if not current_patch_id:
            return set()
        external = f"codex-gate-v1:{self.repo}:{number}:{head}"
        try:
            checks = self.pages(f"commits/{head}/check-runs?filter=all", "check_runs")
        except APIBlocked:
            raise
        except Exception:
            return set()
        refs = set()
        for check in checks:
            if (check.get("name") != EVIDENCE_CHECK
                    or (check.get("app") or {}).get("id") != ACTIONS_APP_ID
                    or check.get("external_id") != external):
                continue
            try:
                saved = json.loads((check.get("output") or {}).get("text") or "")
            except (ValueError, TypeError):
                continue
            if (isinstance(saved, dict) and saved.get("version") == 1
                    and saved.get("head") == head
                    and saved.get("patch_id") == current_patch_id
                    and isinstance(saved.get("base"), dict)
                    and isinstance(saved["base"].get("ref"), str)
                    and saved["base"]["ref"]):
                refs.add(saved["base"]["ref"])
        return refs

    def finding_dispositions(self, comments, inline, head, base, inventory,
                             review_completed, summary_updated, reviews, *,
                             valid_heads=None, allowed_base_refs=None, allow_base_retarget=False):
        candidates = {}
        permissions = {}
        allowed_heads = set(valid_heads) if valid_heads else {head}
        keys = {item["key"] for item in inventory}
        for comment, is_inline in [(c, True) for c in inline] + [(c, False) for c in comments]:
            if is_inline and not comment.get("in_reply_to_id"):
                continue
            targets = decision_targets(comment.get("body", ""), comment.get("in_reply_to_id") if is_inline else None) & keys
            if not targets:
                continue
            user = comment.get("user") or {}
            identity = (type(user.get("id")), user.get("id"), user.get("login"), user.get("type"))
            if identity not in permissions:
                permissions[identity] = self.privileged(user)
            if permissions[identity]:
                for key in targets:
                    candidates.setdefault(key, []).append(comment)
        result = {}
        for item in inventory:
            key = item["key"]
            if key not in candidates:
                continue
            newest = max(candidates[key], key=lambda c: c["id"])
            decision = {"id": newest["id"], "author": newest["user"]["id"], "valid": False,
                        "created": timestamp(newest.get("created_at")),
                        "digest": digest(review_evidence(newest))}
            result[key] = decision
            try:
                value = parse_decision(newest["body"])
                evidence = ([item["root"]] + [r for r in item["replies"]
                            if not r.get("body", "").startswith(DECISION_PREFIX)]
                            if "root" in item else [item.get("comment") or item["review"]])
                evidence += [review for review in reviews if bot(review)]
                changed = [max(timestamp(row[field]) for field in ("updated_at", "submitted_at", "created_at")
                               if row.get(field)) for row in evidence]
                unedited = self.disposition_unedited(newest)
                decision["unedited"] = unedited
                base_ref_ok = True
                if "Base" in value:
                    declared_ref = re.sub(r"@[0-9a-f]{40}$", "", value["Base"].strip())
                    permitted_refs = {base["ref"]} | (set(allowed_base_refs) if allowed_base_refs else set())
                    base_ref_ok = declared_ref in permitted_refs or allow_base_retarget
                decision["head_match"] = value["Head"] in allowed_heads and base_ref_ok
                decision["finding_match"] = ("Finding" not in value if "root" in item else value.get("Finding") == key)
                decision["after_findings"] = decision["created"] > max(changed)
                decision["valid"] = (decision["head_match"]
                    and decision["finding_match"]
                    and review_completed
                    and decision["created"] > max(changed + [timestamp(summary_updated)])
                    and unedited)
            except (KeyError, TypeError, ValueError):
                pass
        return result

    def snapshot(self, number):
        pr = self.repo_call(f"pulls/{number}")
        head = pr["head"]["sha"]
        if pr["state"] != "open" or pr["draft"]:
            raise ValueError("PR must be open and ready")
        comments = self.pages(f"issues/{number}/comments")
        summaries = [c for c in comments if trusted(c) and c["body"].startswith(MARKER)]
        if len(summaries) > 1:
            raise ValueError("Multiple trusted summary comments; ambiguous evidence")
        summary = summaries[0] if summaries else {}
        body = summary.get("body", "")
        try:
            structured = structured_review(summary, head)
        except (ValueError, TypeError, KeyError):
            raise StructuredEvidenceError("Malformed, unsupported, or conflicting structured metadata") from None
        completed = bool(structured and structured["completed"] and structured["current_head"])
        inline = self.pages(f"pulls/{number}/comments")
        reviews = self.pages(f"pulls/{number}/reviews")
        if any(bot(review) for review in reviews):
            updates = self.review_updates(number)
            for review in reviews:
                if bot(review):
                    review["updated_at"] = updates[review["id"]]
        threads = self.review_threads(number)
        if not set(threads).issubset({c["id"] for c in inline}):
            raise ValueError("Review threads missing from inline evidence")
        codex_inline = [c for c in inline if bot(c)]
        for comment in codex_inline:
            if (comment.get("in_reply_to_id") or comment["id"]) not in threads:
                raise ValueError("Codex comment missing from review threads")
        findings = [c["id"] for c in codex_inline
                    if not threads[c.get("in_reply_to_id") or c["id"]]]
        review_findings = []
        for review in reviews:
            if not bot(review) or review.get("commit_id") != head:
                continue
            if not (review["state"] == "CHANGES_REQUESTED"
                    or (review["state"] == "COMMENTED" and review.get("body", "").strip())):
                continue
            associated = [c for c in codex_inline if c.get("pull_request_review_id") == review["id"]]
            try:
                submitted = max(timestamp(review.get("submitted_at")), timestamp(review.get("updated_at")))
            except ValueError:
                submitted = None
            review_findings.append({"id": review["id"], "submitted": submitted,
                                    "resolved_threads": bool(associated) and all(
                                        threads[c.get("in_reply_to_id") or c["id"]] for c in associated)})
        # Plain finding comments have no authoritative reviewed SHA. Treat their
        # known priority badges as ambiguous blockers rather than guessing a head.
        findings += [c["id"] for c in comments if trusted(c)
                     and not c["body"].startswith(MARKER)
                     and re.search(r"\bP[0-3] Badge\b", c["body"])]
        inventory = []
        root_ids = {c.get("in_reply_to_id") or c["id"] for c in codex_inline}
        for identifier in sorted(root_ids):
            root = next(c for c in inline if c["id"] == identifier)
            replies = sorted((c for c in inline if c.get("in_reply_to_id") == identifier), key=lambda c: c["id"])
            inventory.append({"key": "inline:" + str(identifier), "root": review_evidence(root),
                              "resolved": threads[identifier], "replies": [review_evidence(c) for c in replies]})
        for comment in comments:
            if trusted(comment) and not comment["body"].startswith(MARKER) and re.search(r"\bP[0-3] Badge\b", comment["body"]):
                inventory.append({"key": "issue:" + str(comment["id"]), "comment": review_evidence(comment)})
        for review in reviews:
            if not bot(review):
                continue
            substantive = (review["state"] == "CHANGES_REQUESTED" or
                           (review["state"] == "COMMENTED" and review.get("body", "").strip()))
            if substantive and not (is_finding_review_wrapper(review.get("body", ""))
                                    and any(c.get("pull_request_review_id") == review["id"] for c in codex_inline)):
                inventory.append({"key": "review:" + str(review["id"]), "review": review_evidence(review)})
        inventory.sort(key=lambda item: item["key"])
        inventory_digest = digest(inventory)
        review_digest = digest([review_evidence(r) for r in
                                sorted((r for r in reviews if bot(r)), key=lambda r: r["id"])])
        patch_id = self.pr_patch_id(pr["base"]["sha"], head)
        carried = self.carried_evidence(number, head, patch_id, structured, reviews)
        carried_completed = bool(
            carried and structured and not structured["current_head"] and structured["completed"]
            and not structured["failed"] and not structured["unknown_findings"]
            and all(review["commit_sha"] == carried["source_head"] for review in structured["reviews"].values())
        )
        valid_heads = {head}
        if carried:
            valid_heads.add(carried["source_head"])
            carried_proof = carried.get("proof")
            if isinstance(carried_proof, dict):
                for key in ("origin_head", "carried_from"):
                    val = carried_proof.get(key)
                    if isinstance(val, str) and re.fullmatch(r"[0-9a-f]{40}", val):
                        valid_heads.add(val)
        same_head_refs = self.same_head_equivalent_base_refs(number, head, patch_id)
        dispositions = self.finding_dispositions(
            comments, inline, head, base_identity(pr), inventory,
            completed or carried_completed, summary.get("updated_at"), reviews,
            valid_heads=valid_heads, allowed_base_refs=same_head_refs, allow_base_retarget=bool(carried),
        )
        if carried and isinstance(carried.get("proof"), dict) and carried["proof"].get("kind") == "verified_dispositions":
            replies = carried["proof"].get("replies", [])
            expected_replies = {row["finding"]: row for row in replies if isinstance(row, dict) and "finding" in row}
            keys = {item["key"] for item in inventory}
            preserved = (carried.get("conclusion") == "success" and bool(keys)
                         and len(replies) == len(keys) and digest(replies) == carried["proof"].get("digest")
                         and keys == set(expected_replies) == set(dispositions))
            preserved = preserved and all(
                dispositions[key]["id"] == expected_replies[key]["id"]
                and dispositions[key]["author"] == expected_replies[key]["author"]
                and dispositions[key].get("unedited") is True
                and dispositions[key].get("head_match") is True
                and dispositions[key].get("finding_match") is True
                and dispositions[key].get("after_findings") is True
                for key in keys
            )
            if preserved and inventory_digest != carried.get("inventory_digest"):
                replies = remapped_replies(inventory, dispositions, head, carried)
                preserved = replies is not None
                if preserved:
                    carried["remapped_replies"] = replies
            elif preserved:
                preserved = all(dispositions[key]["digest"] == expected_replies[key]["digest"] for key in keys)
            carried["dispositions_preserved"] = preserved
        after = self.repo_call(f"pulls/{number}")
        after_patch_id = patch_id if after["base"]["ref"] == pr["base"]["ref"] else self.pr_patch_id(after["base"]["sha"], head)
        if (after["head"]["sha"] != head
                or not base_compatible(base_identity(pr), base_identity(after), patch_id, after_patch_id)
                or after["state"] != "open" or after["draft"]):
            raise ValueError("PR changed during evidence collection")
        current_head_failed = bool(
            structured and any(
                r.get("commit_sha") == head and r.get("status") == "failed"
                for r in (structured.get("reviews") or {}).values()
            )
        )
        result = {"head": head, "base": base_identity(pr),
                  "summary": digest([summary.get("id"), body, summary.get("updated_at")]),
                  "completed": completed, "review_completed": completed,
                  "failed": current_head_failed,
                  "structured": structured,
                  "findings": findings, "review_findings": review_findings,
                  "inventory": inventory, "inventory_digest": inventory_digest, "review_digest": review_digest,
                  "unresolved_threads": any(not threads[root] for root in root_ids),
                  "dispositions": dispositions}
        if patch_id:
            result["patch_id"] = patch_id
        if carried:
            result["carried"] = carried
        return result



def publish(api, check_id, state, status, reason):
    payload = {"status": "completed" if status in ("success", "failure", "stale") else "in_progress",
               "output": {"title": reason, "summary": "Persisted Codex review observation.",
                          "text": json.dumps(state, sort_keys=True)}}
    proof = state.get("proof") or {}
    if proof.get("kind") == "verified_dispositions":
        attribution = ("Feedback handling includes Devin dispositions." if has_devin_disposition(proof)
                       else "Feedback handling is maintainer-attested.")
        payload["output"]["summary"] += f" {attribution} This is not clean Codex approval."
    if payload["status"] == "completed":
        payload["conclusion"] = "success" if status == "success" else "failure"
    previous = getattr(api, "last_publish", {})
    if previous.get(check_id) == payload:
        return
    api.repo_call(f"check-runs/{check_id}", payload, "PATCH")
    previous[check_id] = payload
    api.last_publish = previous


def run(api, number, clock=time.time, sleep=time.sleep, *, expected_head):
    pr = api.repo_call(f"pulls/{number}")
    if pr["state"] != "open" or pr["draft"]:
        return False
    head = pr["head"]["sha"]
    if head != expected_head:
        return False
    base = base_identity(pr)
    external = f"codex-gate-v1:{api.repo}:{number}:{head}"
    checks = api.pages(f"commits/{head}/check-runs?filter=all", "check_runs")
    current_patch_id = api.pr_patch_id(base["sha"], head) if hasattr(api, "pr_patch_id") else None
    event_floors = {"disposition_floors": dict(getattr(api, "disposition_floors", {}))}
    feedback_external = f"codex-feedback-v1:{api.repo}:{number}:{head}"
    legacy_feedback_prefix = f"codex-feedback-v1:{api.repo}:{number}:{head}:"
    stale_feedback = False
    for check in checks:
        ext_id = check.get("external_id") or ""
        if (check.get("name") != FEEDBACK_CHECK or check.get("head_sha") != head
                or (check.get("app") or {}).get("id") != ACTIONS_APP_ID
                or (ext_id != feedback_external and not ext_id.startswith(legacy_feedback_prefix))):
            continue
        saved = json.loads(check["output"]["text"], object_pairs_hook=unique_object)
        saved_base = saved.get("base") if isinstance(saved, dict) else None
        if (not isinstance(saved, dict) or type(saved.get("version")) is not int or saved["version"] != 1
                or saved.get("head") != head
                or not isinstance(saved_base, dict)
                or not isinstance(saved_base.get("ref"), str) or not saved_base["ref"]
                or not isinstance(saved_base.get("sha"), str)
                or not re.fullmatch(r"[0-9a-f]{40}", saved_base["sha"])
                or check.get("status") != "completed" or check.get("conclusion") != "neutral"
                or not valid_floors(saved.get("disposition_floors"))):
            raise ValueError("Invalid saved feedback event")
        if not base_compatible(saved_base, base, saved.get("patch_id"), current_patch_id):
            stale_feedback = True
        advance_floors(event_floors, saved["disposition_floors"])
    floors = event_floors["disposition_floors"]
    history = [c for c in checks
               if c["name"] in (LEGACY_CHECK, EVIDENCE_CHECK) and c["app"]["id"] == ACTIONS_APP_ID]
    evidence_history = [c for c in history if c["name"] == EVIDENCE_CHECK]
    history = evidence_history if any(c.get("external_id") == external for c in evidence_history) else [
        c for c in history if c["name"] == LEGACY_CHECK]
    owned = [c for c in history if c.get("external_id") == external]
    if sum(c["conclusion"] is None for c in owned) > 1:
        raise ValueError("Multiple active owned checks; refusing ambiguous state")
    if stale_feedback and not current_patch_id:
        raise ValueError("Cannot verify saved feedback against the new base")
    if stale_feedback:
        print("PR base changed; saved feedback cannot approve the intermediate diff", flush=True)
        return False
    now = clock()
    check_id = None
    if owned:
        check = max(owned, key=lambda c: c["id"])
        state = json.loads(check["output"]["text"])
        original_proof = state.get("proof")
        advance_floors(state, floors)
        if state["version"] != 1 or state["head"] != head:
            raise ValueError("Invalid saved observation")
        # A new authorized invocation can recover a failed/expired attempt.
        # Retain its original baseline, but require two fresh stable observations.
        if check["conclusion"] == "failure" or (check["conclusion"] != "success"
                and now - state["started"] >= TIMEOUT):
            state["started"] = now
            state["candidate"] = state["candidate_at"] = None
        # Preserve success only while its exact evidence still agrees.
        current_patch_id = api.pr_patch_id(base["sha"], head) if hasattr(api, "pr_patch_id") else None
        if not base_compatible(state.get("base"), base, state.get("patch_id"), current_patch_id):
            if check["conclusion"] == "success" and original_proof and state.get("patch_id") and current_patch_id:
                print("PR base changed; saved approval cannot approve the intermediate diff", flush=True)
                return False
            state.pop("proof", None)
            state["candidate"] = state["candidate_at"] = None
        elif check["conclusion"] == "success":
            accepted_since = state.get("candidate_at")
            renewed = copy.deepcopy(state)
            renewed.update(started=now, candidate_at=now - INTERVAL)
            try:
                snapshot = api.snapshot(number)
                status, reason = observe(renewed, snapshot, now)
                if status == "success" and original_proof == renewed.get("proof"):
                    current = api.repo_call(f"pulls/{number}")
                    final_patch_id = (snapshot.get("patch_id") if current["base"]["ref"] == base["ref"]
                                      else (api.pr_patch_id(current["base"]["sha"], head) if hasattr(api, "pr_patch_id") else None))
                    if (current["head"]["sha"] == head
                            and base_compatible(base, base_identity(current), snapshot.get("patch_id"), final_patch_id)
                            and current["state"] == "open" and not current["draft"]):
                        return True
            except APIBlocked:
                raise
            except Exception:
                renewed = copy.deepcopy(state)
                renewed.update(started=now, renewal={"proof": original_proof,
                                                   "accepted_since": accepted_since})
            state = renewed
            if ("renewal" not in state and accepted_since is not None
                    and (original_proof is None or original_proof != state.get("proof"))):
                state["review_since"] = max(state.get("review_since", state.get("manual_since", accepted_since)), accepted_since)
            state.pop("proof", None)
            state["candidate"] = state["candidate_at"] = None
        if check["conclusion"] is None and check["name"] == EVIDENCE_CHECK:
            check_id = check["id"]
    else:
        state = {"version": 1, "head": head, "base": base, "started": now, "initialized": False}
    advance_floors(state, floors)
    if check_id is None:
        check = api.repo_call("check-runs", {"name": EVIDENCE_CHECK, "head_sha": head,
                              "external_id": external, "status": "in_progress",
                              "output": {"title": "Observing Codex review", "summary": "Persisted Codex review observation",
                                         "text": json.dumps(state)}})
        check_id = check["id"]
    current_patch_id = api.pr_patch_id(base["sha"], head) if hasattr(api, "pr_patch_id") else None
    if not base_compatible(state.get("base"), base, state.get("patch_id"), current_patch_id):
        publish(api, check_id, state, "stale",
                "PR base changed at the same head; update the PR branch before acceptance")
        return False
    while True:
        try:
            snapshot = api.snapshot(number)
            state.pop("unavailable", None)
            if (snapshot["head"] != head
                    or not base_compatible(base, snapshot["base"],
                                           state.get("patch_id") or current_patch_id,
                                           snapshot.get("patch_id"))):
                state.pop("proof", None)
                status, reason = "stale", "PR head or base changed; observation stopped"
            else:
                if state.get("initialized") is False:
                    state = initialize(snapshot, state["started"]) | {
                                           "disposition_floors": state.get("disposition_floors", {})}
                if "renewal" in state and clock() - state["started"] < TIMEOUT:
                    prior = state["renewal"]
                    comparison = copy.deepcopy(state)
                    observe(comparison, snapshot, clock())
                    if (prior.get("proof") is None or comparison.get("proof") != prior["proof"]):
                        if prior["accepted_since"] is not None:
                            state["review_since"] = max(state.get("review_since", state.get("manual_since", prior["accepted_since"])),
                                                        prior["accepted_since"])
                    del state["renewal"]
                status, reason = observe(state, snapshot, clock())
            if status == "success":
                current = api.repo_call(f"pulls/{number}")
                final_patch_id = (snapshot.get("patch_id") if current["base"]["ref"] == base["ref"]
                                  else (api.pr_patch_id(current["base"]["sha"], head) if hasattr(api, "pr_patch_id") else None))
                if (current["head"]["sha"] != head
                        or not base_compatible(base, base_identity(current), snapshot.get("patch_id"), final_patch_id)
                        or current["state"] != "open" or current["draft"]):
                    state.pop("proof", None)
                    status, reason = "stale", "PR changed before acceptance publication"
            publish(api, check_id, state, status, reason)
            print(status + ": " + reason, flush=True)
            if status != "pending":
                return status == "success"
        except APIBlocked:
            raise
        except Exception as error:
            # Do not log response bodies, credentials, or untrusted PR content.
            state.pop("proof", None)
            state["candidate"] = state["candidate_at"] = None
            reason = "Evidence unavailable: " + (str(error) if isinstance(error, StructuredEvidenceError) else type(error).__name__)
            state["unavailable"] = {"expected_sha": head, "observed_at": clock(), "reason": reason}
            status = "failure" if clock() - state["started"] >= TIMEOUT else "pending"
            publish(api, check_id, state, status, reason)
            print(reason, flush=True)
            if status == "failure":
                return False
        sleep(INTERVAL)


def persist_disposition_floors(api, number, head, base):
    floors = getattr(api, "disposition_floors", {})
    if not floors:
        return
    state = {"version": 1, "head": head, "base": base, "disposition_floors": floors}
    patch_id = api.pr_patch_id(base["sha"], head) if hasattr(api, "pr_patch_id") else None
    if patch_id:
        state["patch_id"] = patch_id
    marker = api.repo_call("check-runs", {"name": FEEDBACK_CHECK, "head_sha": head,
                  "external_id": f"codex-feedback-v1:{api.repo}:{number}:{head}",
                  "status": "completed", "conclusion": "neutral",
                  "output": {"title": "Authorized feedback changed",
                             "summary": "Decision history retained for required review reruns.",
                             "text": json.dumps(state, sort_keys=True)}})
    return timestamp(marker.get("completed_at"))


def rerun_required_job(api, number, job_name, workflow_path, clock=time.time, sleep=time.sleep, *, observed_after=None):
    pr = api.repo_call(f"pulls/{number}")
    head, base = pr["head"]["sha"], base_identity(pr)
    marker_time = persist_disposition_floors(api, number, head, base)
    if observed_after is not None and marker_time is not None:
        observed_after = max(observed_after, marker_time)
    started = clock()
    while True:
        if pr["state"] != "open" or pr["draft"] or pr["head"]["sha"] != head or pr["base"]["ref"] != base["ref"]:
            return False
        checks = api.pages(f"commits/{head}/check-runs?filter=all", "check_runs")
        for check in sorted(checks, key=lambda row: row["id"], reverse=True):
            if (check.get("name") != job_name or check.get("head_sha") != head
                    or (check.get("app") or {}).get("id") != ACTIONS_APP_ID):
                continue
            match = re.fullmatch(r"https://github\.com/" + re.escape(api.repo)
                                 + r"/actions/runs/([1-9][0-9]*)/job/([1-9][0-9]*)",
                                 check.get("details_url") or "")
            if not match:
                continue
            run_id, job_id = map(int, match.groups())
            job = api.repo_call(f"actions/jobs/{job_id}")
            if (job.get("id") != job_id or job.get("run_id") != run_id or job.get("name") != job_name
                    or job.get("check_run_url") != f"https://api.github.com/repos/{api.repo}/check-runs/{check['id']}"):
                continue
            workflow = api.repo_call(f"actions/runs/{run_id}")
            if (workflow.get("id") != run_id or workflow.get("event") != "pull_request_target"
                    or (workflow.get("path") or "").partition("@")[0] != workflow_path
                    or not any(row.get("number") == number and (row.get("head") or {}).get("sha") == head
                               and (row.get("base") or {}).get("ref") == base["ref"]
                               for row in workflow.get("pull_requests", []))):
                continue
            try:
                native_started = timestamp(job.get("started_at"))
            except ValueError:
                native_started = None
            if observed_after is not None and native_started is not None and native_started > observed_after:
                print("Current native review attempt covers this observer", flush=True)
                return True
            if job.get("status") == "completed" and workflow.get("status") == "completed":
                current = api.repo_call(f"pulls/{number}")
                if (current["state"] != "open" or current["draft"]
                        or current["head"]["sha"] != head or current["base"]["ref"] != base["ref"]):
                    return False
                try:
                    api.repo_call(f"actions/jobs/{job_id}/rerun", {}, "POST")
                except APIBlocked as error:
                    try:
                        latest = api.repo_call(f"actions/runs/{run_id}")
                    except Exception:
                        raise error
                    attempt, latest_attempt = workflow.get("run_attempt"), latest.get("run_attempt")
                    if (latest.get("id") != run_id or type(attempt) is not int or attempt <= 0
                            or type(latest_attempt) is not int or latest_attempt <= attempt):
                        raise
                else:
                    print("Requested native required review rerun", flush=True)
                    return True
            break
        if clock() - started >= RERUN_TIMEOUT:
            print("No completed current native required job available to rerun", flush=True)
            return False
        sleep(INTERVAL)
        pr = api.repo_call(f"pulls/{number}")


def privileged_disposition_event(api, event):
    sender, author = event.get("sender"), event["comment"].get("user")
    if not api.privileged(sender):
        return False
    if sender["type"] == "Bot":
        return api.authorized_devin(author)
    return event.get("action") in ("edited", "deleted") or api.privileged(author)


def main():
    required = os.environ.get("CODEX_REQUIRED_REVIEW") == "true"
    if required and os.environ["GITHUB_EVENT_NAME"] != "pull_request_target":
        raise ValueError("Required review needs a trusted pull_request_target event")
    if not required and os.environ["GITHUB_EVENT_NAME"] not in ("issue_comment", "pull_request_review_comment", "pull_request_review", "workflow_dispatch"):
        raise ValueError("Unsupported caller event")
    required_job = os.environ.get("CODEX_REQUIRED_JOB", "")
    if not required and not required_job:
        raise ValueError("Missing required job to rerun")
    api = GitHub(os.environ["GITHUB_TOKEN"], os.environ["GITHUB_REPOSITORY"])
    with open(os.environ["GITHUB_EVENT_PATH"]) as event_file:
        event = json.load(event_file)
    number = int(event.get("pull_request", {}).get("number")
                 or event.get("issue", {}).get("number")
                 or event.get("inputs", {}).get("pr", 0))
    if number <= 0:
        raise ValueError("Missing PR number")
    if os.environ["GITHUB_EVENT_NAME"] == "pull_request_review" and not bot(event.get("review", {})):
        return
    if os.environ["GITHUB_EVENT_NAME"] in ("issue_comment", "pull_request_review_comment"):
        if os.environ["GITHUB_EVENT_NAME"] == "issue_comment" and not event["issue"].get("pull_request"):
            return
        comment = event["comment"]
        if not trusted(comment):
            previous = event.get("changes", {}).get("body", {}).get("from", "")
            bodies = [comment.get("body", ""), previous]
            if (any(body.startswith(DECISION_PREFIX) for body in bodies)
                    and privileged_disposition_event(api, event)):
                api.disposition_floors = {key: comment["id"] for body in bodies
                                          for key in decision_targets(body, comment.get("in_reply_to_id"))}
            elif os.environ["GITHUB_EVENT_NAME"] != "pull_request_review_comment":
                return
    if required:
        pr = event["pull_request"]
        source_repo = (pr["head"].get("repo") or {}).get("full_name")
        if (source_repo != os.environ["GITHUB_REPOSITORY"]
                or (pr.get("user") or {}).get("login") == "dependabot[bot]"):
            raise ValueError("Required review does not support fork or Dependabot PRs")
        expected_head = pr["head"]["sha"]
        if not isinstance(expected_head, str) or not re.fullmatch(r"[0-9a-f]{40}", expected_head):
            raise ValueError("Missing or malformed event head")
        accepted = run(api, number, expected_head=expected_head)
        raise SystemExit(0 if accepted is True else 1)
    prefix = api.repo + "/"
    workflow_ref = os.environ.get("GITHUB_WORKFLOW_REF", "")
    if not workflow_ref.startswith(prefix):
        raise ValueError("Missing trusted caller workflow identity")
    workflow_path, separator, ref = workflow_ref[len(prefix):].partition("@")
    if not separator or not ref or not re.fullmatch(r"\.github/workflows/[^/@]+\.ya?ml", workflow_path):
        raise ValueError("Invalid caller workflow identity")
    observer_run_id = os.environ.get("GITHUB_RUN_ID", "")
    if not re.fullmatch(r"[1-9][0-9]*", observer_run_id):
        raise ValueError("Missing trusted observer run identity")
    observer_run = api.repo_call(f"actions/runs/{observer_run_id}")
    if observer_run.get("id") != int(observer_run_id):
        raise ValueError("Observer run identity mismatch")
    observed_after = timestamp(observer_run.get("run_started_at"))
    if not rerun_required_job(api, number, required_job, workflow_path, observed_after=observed_after):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
