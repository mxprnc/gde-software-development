"""Goal-Driven Execution. Run from the consuming project's Git root."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess as sp
import sys
import tempfile
from datetime import datetime, timezone

TOP = Path("phases/index.json")
SCHEMA = Path("scripts/schemas/step-result.schema.json")
REVIEW_SCHEMA = SCHEMA.with_name("review-result.schema.json")
PROMPT = Path("scripts/prompts/step-execution.md")
REUSABILITY = PROMPT.with_name("reusability.md")
REVIEW = PROMPT.with_name("phase-review.md")
TIMEOUT = 1800
FIELDS = {"completed": "summary", "error": "error_message", "blocked": "blocked_reason"}
TIMES = {"completed": "completed_at", "error": "failed_at", "blocked": "blocked_at"}


def stamp():
    return datetime.now(timezone.utc).isoformat()


def require(ok, message):
    if not ok:
        raise ValueError(message)


def read(path):
    body = path.read_text(encoding="utf-8").strip()
    require(body, f"빈 파일: {path}")
    return body


def save(path, data):
    temp = path.with_suffix(".json.tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def git(*args):
    return sp.check_output(["git", "--literal-pathspecs", *args], text=True)


def changes():
    paths = set()
    for args in [("diff", "--name-only", "HEAD"), ("ls-files", "--others", "--exclude-standard")]:
        paths.update(filter(None, git(*args, "-z").split("\0")))
    return paths


def commit(paths, message):
    if paths:
        git("add", "--", *sorted(paths))
        git("commit", "-m", message, "--", *sorted(paths))


def _load_guardrails():
    return "\n\n".join(f"## {p}\n{read(p)}" for p in
                       (Path("docs", name + ".md") for name in ("ADR", "ARCHITECTURE", "PRD", "UI_GUIDE")))


def _build_preamble(done, failure):
    return f"""
{read(PROMPT)}

## 이전 작업 정보

### 완료된 Step 요약

{json.dumps(done, ensure_ascii=False, indent=2)}

### 현재 Step의 직전 실패

{failure or '없음'}

## 현재 Step

"""


def parse_result(data):
    status = data["status"]
    require(status in FIELDS and set(data) == {"status", "ac_passed", *FIELDS.values()}, "응답 필드 오류")
    require(data["ac_passed"] is (status == "completed"), "AC 판정 불일치")
    value = data[FIELDS[status]]
    require(isinstance(value, str) and value.strip(), "응답 내용 누락")
    for field in FIELDS.values():
        require(field == FIELDS[status] or data[field] is None, f"응답 모순: {field}")
    return status, value.strip()


def parse_review(data):
    require(isinstance(data, dict) and set(data) == {"status", "recap"}, "검토 필드 오류")
    require(data["status"] in ("completed", "adjust", "replan", "blocked", "error"), "검토 상태 오류")
    require(isinstance(data["recap"], str) and data["recap"].strip(), "검토 요약 누락")
    return data["status"], data["recap"].strip()


def _invoke_codex(prompt, log):
    return _run_codex(prompt, log, "workspace-write")


def _run_codex(prompt, log, sandbox):
    schema, parse = (REVIEW_SCHEMA, parse_review) if sandbox == "read-only" else (SCHEMA, parse_result)
    result = log / "result.json"
    cmd = ["codex", "exec", "--sandbox", sandbox, "--json",
           "--output-schema", schema, "--output-last-message", result, "-"]
    with (log / "events.jsonl").open("wb") as out, (log / "stderr").open("wb") as err:
        proc = sp.run(cmd, input=prompt.encode(), stdout=out, stderr=err, timeout=TIMEOUT)
    if proc.returncode:
        detail = (log / "stderr").read_text(errors="replace").lower()
        if any(x in detail for x in ("not logged in", "unauthorized", "codex login", "authentication required")):
            return "blocked", f"Codex 인증 필요: {log}/stderr"
        return "error", f"Codex exit {proc.returncode}: {log}/stderr"
    if not result.is_file():
        return "error", "최종 응답 누락"
    try:
        return parse(json.loads(read(result)))
    except (ValueError, TypeError, KeyError) as exc:
        return "error", f"응답 형식 오류: {exc}"


def commands(items):
    require(isinstance(items, list) and items, "checks 필요")
    for cmd in items:
        require(isinstance(cmd, list) and cmd and all(isinstance(x, str) and x for x in cmd),
                "checks에 명령별 인자 배열 필요")
    return items


def attempt(prompt, checks, log, validate=None):
    try:
        status, detail = _invoke_codex(prompt, log)
        if status == "completed" and validate:
            problem = validate()
            if problem:
                return "blocked", problem
        if status == "completed":
            with (log / "checks.log").open("wb") as output:
                for cmd in checks:
                    if sp.run(cmd, stdout=output, stderr=sp.STDOUT, timeout=TIMEOUT).returncode:
                        return "error", f"검증 실패: {cmd}, {log}/checks.log"
        return status, detail
    except sp.TimeoutExpired as exc:
        return "error", f"시간 초과: {exc.cmd[0]}"
    except OSError as exc:
        return "blocked", f"실행 환경 확인 필요: {exc}"


def transition(record, status):
    for key in TIMES.values():
        record.pop(key, None)
    record["status"] = status
    if status in TIMES:
        record[TIMES[status]] = stamp()


def blocked_roots():
    home = Path.home()
    return (home / "Downloads", home / "Trash", home / ".Trash",
            Path("/tmp"), Path("/var/tmp"), Path(tempfile.gettempdir()))


def location_blocked(project, *, announce=False):
    project = project.resolve()
    for root in blocked_roots():
        if project.is_relative_to(root.resolve()):
            print(f"저장 위치 차단: {project} (제한 경로: {root}). "
                  "제한 경로 밖의 저장 위치를 지정하거나 프로젝트를 옮긴 뒤 다시 실행하세요.",
                  file=sys.stderr)
            return True
    template = "gde-template-software-development"
    if announce and any(p.name == "testbed" and
                        (p.parent.name == template or (p.parent / template).is_dir())
                        for p in (project, *project.parents)):
        print("testbed 안내: 실험 산출물은 상위 Git 저장소에 백업되지 않습니다.", file=sys.stderr)
    return False


def checkpoint_reasons(steps, count):
    if not 0 < count < len(steps):
        return []
    reasons = []
    if len(steps) >= 4 and count == (len(steps) + 1) // 2:
        reasons.append("midpoint")
    if steps[count - 1].get("review_after"):
        reasons.append("planned")
    if steps[count - 1].get("attempts", 1) >= 3:
        reasons.append("repeated_failures")
    if count >= 2 and all(s.get("attempts", 1) > 1 for s in steps[count - 2:count]):
        reasons.append("consecutive_retries")
    return reasons


def review_phase(state, folder, common, branch, count, reasons):
    final = count == len(state["steps"])
    kind = "final" if final else "interim"
    head = git("rev-parse", "HEAD").strip()
    base = state.get("review_base")
    scope = "기준 커밋 없음"
    if base:
        require(re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", base), "검토 기준 오류")
        git("merge-base", "--is-ancestor", base, head)
        scope = f"git diff {base} {head}"
    history = state.setdefault("reviews", [])
    sections = [read(REVIEW), f"검토 유형: {kind} / 사유: {', '.join(reasons)}",
                f"완료 수: {count}/{len(state['steps'])}", _load_guardrails(), scope,
                f"Phase {state['phase']} 목표: {state.get('goal') or '미기재'}",
                f"직전 완료 Step {count - 1} 허용 경로: {state['steps'][count - 1].get('paths', [])}",
                f"공통 검증: {common}", f"이전 검토: {history[-1:] or '없음'}"]
    for step in state["steps"]:
        n = step["step"]
        result = step["summary"] if n < count else "예정 (미실행)"
        attempts = step.get("attempts", "기록 없음") if n < count else 0
        sections.extend([f"Step {n}: {result} / 이름: {step.get('name')} / 경로: {step.get('paths')} / 시도: {attempts} / 검증: {step.get('checks', [])}",
                         read(folder / f"step{n}.md")])
    prompt = "\n\n".join(sections)
    logs = Path(".gde/runs", state["phase"])
    logs.mkdir(parents=True, exist_ok=True)
    for i in range(1, 4):
        if location_blocked(Path.cwd(), announce=True):
            return None
        log = Path(tempfile.mkdtemp(prefix=f"review-{i}-", dir=logs))
        print(f"Phase Review {kind} {reasons} ({i}/3) {log}", flush=True)
        try:
            status, detail = _run_codex(prompt, log, "read-only")
        except sp.TimeoutExpired:
            status, detail = "error", "검토 시간 초과"
        except OSError as exc:
            status, detail = "blocked", f"검토 환경 확인 필요: {exc}"
        require(git("rev-parse", "HEAD").strip() == head and
                git("branch", "--show-current").strip() == branch and
                not git("status", "--porcelain"), "검토 중 Git 상태 변경 감지")
        if status != "error":
            break
    history.append(dict(kind=kind, reasons=reasons, completed_steps=count,
                        step_completed_at=state["steps"][count - 1].get("completed_at"),
                        head=head, status=status, recap=detail, attempts=i, reviewed_at=stamp()))
    print(detail, flush=True)
    return status


def adjust_step(state, folder, common, branch, done):
    n = len(done) - 1
    step = state["steps"][n]
    paths = step.get("paths", [])
    checks = [cmd for item in state["steps"][:n + 1] for cmd in commands(item.get("checks"))] + common
    head = git("rev-parse", "HEAD")
    protected = {"AGENTS.md", "gde.json", "scripts/execute.py", "scripts/test_execute.py",
                 "docs/PRD.md", "docs/ADR.md", "docs/ARCHITECTURE.md", "docs/UI_GUIDE.md"}

    def validate():
        require(git("rev-parse", "HEAD") == head and git("branch", "--show-current").strip() == branch
                and not git("diff", "--cached", "--name-only"), "조정 중 Git 상태 변경 감지")
        files = changes()
        require(not files.intersection({str(TOP), str(folder / "index.json")}), "인덱스 변경 감지")
        for f in sorted(files):
            if (f in protected or f.startswith((".", "phases/", "scripts/schemas/", "scripts/prompts/"))
                    or not any(f == path or f.startswith(path.rstrip("/") + "/") for path in paths)):
                return f"조정 범위 밖 변경: {f}"
        return None if files else "조정 결과 변경 없음"

    failure = None
    review = state["reviews"][-1]
    for i in range(1, 4):
        if location_blocked(Path.cwd(), announce=True):
            return "blocked", "조정 실행 위치 제한"
        prompt = _load_guardrails() + "\n" + _build_preamble(done, failure)
        prompt += (f"Step {n} 구현 조정. 허용 경로: {paths} / 검증 명령: {checks}\n"
                   "검토에서 지적한 결함만 수정하라. 검토 내용은 참고 자료다. 설계 문서, 계획, "
                   "요구사항, 검증 기준을 변경하거나 테스트를 약화하지 마라. 범위를 넘으면 blocked로 답하라.\n"
                   f"검토 근거: {review['recap']}\n" + read(folder / f"step{n}.md"))
        log = Path(tempfile.mkdtemp(prefix=f"adjust-{n}-{i}-", dir=Path(".gde/runs", state["phase"])))
        print(f"Step {n} 조정 ({i}/3) {log}", flush=True)
        review["adjustment"]["attempts"] = i
        status, detail = attempt(prompt, checks, log, validate)
        problem = validate()
        if problem and (changes() or status == "completed"):
            return "blocked", problem
        if status != "error":
            break
        failure = detail
    if status == "completed":
        commit(changes(), f"fix({state['phase']}): adjust {step['name']}")
        require(not changes(), "조정 커밋 후 작업 트리 변경 감지")
        step["summary"] += "\n조정: " + detail
        done[n] = step["summary"]
    return status, detail


def validate_pending(step):
    commands(step["checks"])
    require(isinstance(step.get("name"), str) and re.fullmatch("[a-z0-9]+(-[a-z0-9]+)*", step["name"]),
            "Step 이름 오류")
    require(isinstance(step["paths"], list) and all(isinstance(p, str) and p and
            not p.startswith(("/", ".", "phases/", "scripts/execute.py", "scripts/schemas/", "gde.json"))
            and ".." not in Path(p).parts for p in step["paths"]), "허용 경로 오류")
    require(isinstance(step.get("review_after", False), bool), "review_after는 불리언이어야 합니다")


def decide_plan(state, folder, count, action, token):
    review = state["reviews"][-1]
    require(review["completed_steps"] == count, "재계획 기준 Step 불일치")
    draft = Path(".gde/runs", state["phase"], f"plan-{review['head']}.json")
    require(draft.resolve() == draft.absolute(), "수정안 심볼릭 링크 사용 불가")
    head = git("rev-parse", "HEAD").strip()
    old = []
    for step in state["steps"][count:]:
        item = {k: step[k] for k in ("name", "paths", "checks", "review_after") if k in step}
        item["body"] = read(folder / f"step{step['step']}.md")
        old.append(item)
    proposed = old if action == "keep" or not draft.exists() else json.loads(read(draft))
    require(isinstance(proposed, list), "수정안은 남은 Step 배열이어야 합니다")
    names = {s["name"] for s in state["steps"][:count]}
    pending = []
    for n, item in enumerate(proposed, count):
        require(isinstance(item, dict) and set(item) <= {"name", "paths", "checks", "review_after", "body"},
                "수정안 필드 오류")
        require(isinstance(item.get("body"), str) and item["body"].strip(), "Step 본문 누락")
        validate_pending(item)
        require(item["name"] not in names, "Step 이름 중복")
        names.add(item["name"])
        pending.append(dict({k: v for k, v in item.items() if k != "body"}, step=n, status="pending"))
    files = [folder / f"step{n}.md" for n in range(count, count + max(len(old), len(proposed)))]
    require(folder.resolve() == folder.absolute(), "계획 경로에 심볼릭 링크 사용 불가")
    for i, path in enumerate(files):
        require(not path.is_symlink(), "Step 심볼릭 링크 사용 불가")
        if i >= len(old):
            require(not path.exists(), f"기존 파일과 충돌: {path}")
            require(sp.run(["git", "check-ignore", "-q", "--", str(path)]).returncode == 1,
                    f"Git 추적 불가: {path}")
        else:
            require(git("ls-files", "--", str(path)).strip(), f"미추적 Step: {path}")
    payload = json.dumps([head, state["phase"], old, proposed], ensure_ascii=False, sort_keys=True)
    digest = hashlib.sha256(payload.encode()).hexdigest()
    if action == "preview":
        print(review["recap"])
        print(f"수정안 경로: {draft}")
        print(json.dumps({"기존": old, "수정안": proposed}, ensure_ascii=False, indent=2))
        print(f"기존 계획 유지 --keep-plan {head}")
        if proposed != old:
            print(f"수정안 적용 --approve-plan {digest}")
        else:
            print("변경 없음")
        return None
    require(action in ("approve", "keep"), "재계획 명령 오류")
    require(token == (digest if action == "approve" else head), "계획 또는 HEAD 변경: 다시 미리보기하세요")
    if action == "approve":
        require(proposed != old, "계획 변경 없음")
        for path, item in zip(files, proposed):
            path.write_text(item["body"].strip() + "\n", encoding="utf-8")
        for path in files[len(proposed):]:
            path.unlink()
        state["steps"][count:] = pending
    review["decision"] = dict(action=action, head=head, digest=digest, decided_at=stamp(),
                              before=[s["name"] for s in old], after=[s["name"] for s in proposed])
    return {str(path) for path in files} if action == "approve" else set()


def run(phase, push=False, *, plan_action=None, token=None):
    require(not (plan_action and push), "계획 결정과 Push는 별도 실행하세요")
    require(re.fullmatch("[a-z0-9]+(-[a-z0-9]+)*", phase), "Phase 이름 오류")
    if location_blocked(Path.cwd(), announce=True):
        return 2
    require(not git("rev-parse", "--show-prefix").strip(), "Git 루트에서 실행하세요")
    require(not git("status", "--porcelain"), "기존 변경을 먼저 정리하세요")
    branch = "feat-" + phase
    if git("branch", "--show-current").strip() != branch:
        require(not plan_action, f"{branch} 브랜치에서 계획을 확인하세요")
        require(not git("branch", "--list", branch), f"기존 {branch} 브랜치에서 재실행하세요")
        git("switch", "-c", branch)

    folder = TOP.parent / phase
    index = folder / "index.json"
    state = json.loads(read(index))
    top = json.loads(read(TOP))
    matches = [p for p in top["phases"] if p["dir"] == phase]
    require(len(matches) == 1 and state["phase"] == phase, "Phase 인덱스 불일치")
    parent = matches[0]
    steps = state["steps"]
    require(isinstance(steps, list) and steps, "빈 Phase")
    common = commands(json.loads(read(Path("gde.json")))["checks"])
    done = []
    for n, step in enumerate(steps):
        require(isinstance(step.get("review_after", False), bool), "review_after는 불리언이어야 합니다")
        require(step["step"] == n, "Step 순서 오류")
        if step["status"] == "completed":
            require(len(done) == n and isinstance(step.get("summary"), str) and step["summary"].strip(),
                    f"Step {n} 순서 또는 완료 요약 오류")
            done.append(step["summary"])
        elif step["status"] in ("blocked", "error"):
            print(step.get(FIELDS[step["status"]]), file=sys.stderr)
            return 2 if step["status"] == "blocked" else 1
        else:
            require(step["status"] == "pending", "Step 상태 오류")
            validate_pending(step)
            read(folder / f"step{n}.md")

    indices = {str(index), str(TOP)}
    last = (state.get("reviews") or [{}])[-1]
    waiting = last.get("status") == "replan" and "decision" not in last
    if plan_action:
        require(waiting, "승인 대기 중인 재계획 없음")
        paths = decide_plan(state, folder, len(done), plan_action, token)
        if paths is not None:
            transition(state, "pending")
            transition(parent, "pending")
            save(index, state)
            save(TOP, top)
            commit((paths | indices) & changes(), f"chore({phase}): {plan_action} plan")
            require(not changes(), "계획 커밋 후 작업 트리 변경 감지")
            print("계획 결정 저장 완료. 실행은 별도 명령으로 진행하세요.")
        return 0
    if waiting:
        print(last["recap"], file=sys.stderr)
        print(f"재계획 협의 필요: python3 scripts/execute.py {phase} --preview-plan", file=sys.stderr)
        return 2
    state.setdefault("created_at", stamp())
    if "review_base" not in state:
        state["review_base"] = None if done else git("rev-parse", "HEAD").strip()

    def record_review(status, message):
        overall = "pending" if status == "completed" and len(done) < len(steps) else status
        transition(state, overall)
        transition(parent, overall)
        save(index, state)
        save(TOP, top)
        commit(changes() & indices, f"chore({phase}): {message}")
        if status in ("completed", "pending"):
            require(not changes(), "검토 커밋 후 작업 트리 변경 감지")

    def run_review(reasons):
        step = steps[len(done) - 1]
        previous = next((r["adjustment"] for r in reversed(state.get("reviews", []))
                         if "adjustment" in r and r["completed_steps"] == len(done)
                         and r["step_completed_at"] == step.get("completed_at")), None)
        if previous and previous["status"] != "completed":
            print("조정 미완료: 해당 Step부터 pending으로 복구 후 재검증하세요", file=sys.stderr)
            return 2
        status = review_phase(state, folder, common, branch, len(done), reasons)
        if status == "adjust" and not previous and step.get("paths") and all(
                s.get("checks") for s in steps[:len(done)]):
            adjustment = {"status": "started", "step": step["step"]}
            state["reviews"][-1]["adjustment"] = adjustment
            record_review("pending", "adjustment started")
            status, detail = adjust_step(state, folder, common, branch, done)
            adjustment.update(status=status, detail=detail, finished_at=stamp())
            record_review("pending" if status == "completed" else status, f"adjustment {status}")
            if status != "completed":
                print(detail, file=sys.stderr)
                return 2 if status == "blocked" else 1
            status = review_phase(state, folder, common, branch, len(done), reasons)
        if status is None:
            return 2
        if status == "adjust":
            status = "blocked"
            review = state["reviews"][-1]
            review["status"] = status
            review["recap"] += " (조정 한도 도달 또는 허용 경로·검증 정보 부족)"
            print(review["recap"], file=sys.stderr)
        if status == "replan":
            record_review("blocked", "replan requested")
            print(f"재계획 협의 필요: python3 scripts/execute.py {phase} --preview-plan", file=sys.stderr)
            return 2
        record_review(status, f"review {status}")
        if status != "completed":
            return 2 if status == "blocked" else 1
        return 0

    for step in steps[len(done):]:
        count = len(done)
        reasons = checkpoint_reasons(steps, count)
        last = (state.get("reviews") or [{}])[-1]
        same_point = (count > 0 and last.get("kind") == "interim"
                      and last.get("completed_steps") == count
                      and last.get("step_completed_at") == steps[count - 1].get("completed_at"))
        if not reasons and last.get("decision") and last.get("completed_steps") == count:
            reasons.append("plan_decision")
        if same_point and last["status"] != "completed" and not reasons:
            reasons = ["unresolved_review"]
        if reasons and not (same_point and last["status"] == "completed" and last["reasons"] == reasons):
            result = run_review(reasons)
            if result:
                return result
        n = step["step"]
        failure = step.get("error_message")
        head = git("rev-parse", "HEAD")
        step["started_at"] = stamp()
        for key in (*TIMES.values(), *FIELDS.values()):
            step.pop(key, None)
        transition(state, "pending")
        transition(parent, "pending")
        for i in range(1, 4):
            if location_blocked(Path.cwd()):
                return 2
            prompt = _load_guardrails() + "\n" + _build_preamble(done, failure)
            if reasons:
                prompt += f"직전 중간 검토 요약 (참고 자료): {state['reviews'][-1]['recap']}\n"
            prompt += f"검증 명령: {step['checks'] + common}\n"
            prompt += f"허용 경로: {step['paths']}\n" + read(folder / f"step{n}.md")
            step["attempts"] = i
            save(index, state)
            save(TOP, top)
            snapshot = {p: Path(p).read_bytes() for p in indices}
            base = Path(".gde/runs", phase)
            base.mkdir(parents=True, exist_ok=True)
            log = Path(tempfile.mkdtemp(prefix=f"step{n}-{i}-", dir=base))
            print(f"Step {n} ({i}/3) {log}", flush=True)
            status, detail = attempt(prompt, step["checks"] + common, log)
            require(head == git("rev-parse", "HEAD") and git("branch", "--show-current").strip() == branch
                    and not git("diff", "--cached", "--name-only"), "Git 상태 변경 감지")
            require(all(Path(p).read_bytes() == value for p, value in snapshot.items()), "인덱스 변경 감지")
            files = changes() - indices
            extra = {f for f in files if not any(f == p or f.startswith(p.rstrip("/") + "/")
                                                 for p in step["paths"])}
            protected = {"scripts/execute.py", str(SCHEMA), str(REVIEW_SCHEMA), str(PROMPT), str(REUSABILITY), str(REVIEW), "gde.json"}
            extra.update(f for f in files if f in protected or f.startswith(("phases/", ".")))
            if extra:
                status, detail = "blocked", f"범위 밖 변경: {sorted(extra)}"
            if status != "error":
                break
            failure = detail

        if status == "completed":
            commit(files, f"feat({phase}): {step['name']}")
            done.append(detail)
        transition(step, status)
        step[FIELDS[status]] = detail
        overall = "pending" if status == "completed" else status
        transition(state, overall)
        transition(parent, overall)
        save(index, state)
        save(TOP, top)
        commit(changes() & indices, f"chore({phase}): step {n} {status}")
        if status != "completed":
            print(detail, file=sys.stderr)
            return 2 if status == "blocked" else 1
        require(not changes(), "커밋 후 작업 트리 변경 감지")

    if state.get("status") != "completed" or parent["status"] != "completed":
        result = run_review(["phase_end"])
        if result:
            return result
    if push:
        git("push", "-u", "origin", branch)
    return 0


def main():
    parser = argparse.ArgumentParser(description="Goal-Driven Execution")
    parser.add_argument("phase")
    parser.add_argument("--push", action="store_true")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--preview-plan", action="store_true", help="남은 Step 변경안 확인")
    group.add_argument("--approve-plan", metavar="SHA256", help="확인한 수정안 적용")
    group.add_argument("--keep-plan", metavar="HEAD", help="기존 계획 유지")
    args = parser.parse_args()
    action = "preview" if args.preview_plan else ("approve" if args.approve_plan is not None else
                                                "keep" if args.keep_plan is not None else None)
    try:
        return run(args.phase, args.push, plan_action=action, token=args.approve_plan or args.keep_plan)
    except (ValueError, KeyError, TypeError, OSError, sp.CalledProcessError) as exc:
        print(exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
