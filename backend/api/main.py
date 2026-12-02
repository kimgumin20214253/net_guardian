import asyncio
import glob
import json
import os
import random
import time

import joblib
import pandas as pd
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

import fault_tiers

# 코파일럿(RAG 챗봇)은 실시간 진단 경로와 완전히 독립된 보조 기능이다.
# 여기서 import 에러가 나더라도(패키지 누락, 지식베이스 JSON 문제 등) 기존 /predict,
# /telemetry/latest, /scenario 등 핵심 엔드포인트는 절대 영향받지 않도록 격리한다.
try:
    import copilot as copilot_module
    COPILOT_AVAILABLE = True
    COPILOT_IMPORT_ERROR = None
except Exception as e:  # noqa: BLE001 - 코파일럿 로드 실패를 절대 서버 기동 실패로 전파하지 않음
    copilot_module = None
    COPILOT_AVAILABLE = False
    COPILOT_IMPORT_ERROR = str(e)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODEL_PATH = os.path.join(BASE_DIR, "models", "rf_best_accuracy.pkl")
DEMO_DATA_DIR = os.path.join(BASE_DIR, "raw_dataset_20260904")
FEATURES = ["rtt", "loss_flag", "jitter"]

# train_and_benchmark.py / evaluate.py와 동일한 4대 시나리오 라벨 체계
# action_guide 문구는 database/rule_thresholds.db에 있던 논문 기반 대응 가이드를 그대로 가져옴
SCENARIO_INFO = {
    0: {
        "code": "normal",
        "name_ko": "정상",
        "severity": "ok",
        "action_guide": "PLC 로봇 제어 명령 안정 상태. 추가 조치 불필요.",
    },
    1: {
        "code": "delay",
        "name_ko": "지연 장애",
        "severity": "warning",
        "action_guide": "⚠️ 경고: 네트워크 대역폭 포화. 비가동성 트래픽 대역폭 제한(Action) 트리거.",
    },
    2: {
        "code": "loss",
        "name_ko": "유실 장애",
        "severity": "danger",
        "action_guide": "🚨 위험: EMI 오염 수렴. 공정 데이터 유실 방지를 위해 노이즈 감쇄 필터 모드 전환 명령어 송신.",
    },
    3: {
        "code": "combined",
        "name_ko": "복합 장애",
        "severity": "critical",
        "action_guide": "💥 치명적 재난: 네트워크 마비. 공격 IP 차단 및 방화벽 룰셋 강제 적용.",
    },
}
DEMO_SCENARIO_FILES = {
    0: "scenario_A_raw.csv",
    1: "scenario_B_raw.csv",
    2: "scenario_C_raw.csv",
    3: "scenario_D_raw.csv",
}
# network/server.py, packet_analyzer.py와 동일한 매핑 - 여기 쓰는 값을 그대로
# .current_label에 적으면 두 스크립트가 즉시 읽어서 지연/유실을 실제로 재현한다.
SCENARIO_LABEL_MAP = {"A": 0, "B": 1, "C": 2, "D": 3}
CURRENT_LABEL_PATH = os.path.join(BASE_DIR, ".current_label")

# 산업 네트워크(사이트) 여러 개를 동시에 보여주기 위한 설정.
# site-1은 기존 단일 사이트 때 쓰던 파일명을 그대로 써서, 지금까지 쓰던 실행 방법(.current_label,
# net_guardian_scenario_dataset.csv)이 전혀 안 바뀐다. site-2/site-3는 새 포트·파일로 분리된 사이트이며,
# network/server.py와 packet_analyzer.py를 각각 NG_SERVER_PORT/NG_LABEL_FILE,
# PA_MODBUS_PORT/PA_LABEL_FILE/PA_OUTPUT_FILE 환경변수로 맞춰 실행해야 데이터가 들어온다.
SITES = {
    "site-1": {
        "name": "1공장 - 생산라인 A",
        "port": 5020,
        "label_file": os.path.join(BASE_DIR, ".current_label"),
        "csv": os.path.join(BASE_DIR, "data", "net_guardian_scenario_dataset.csv"),
    },
    "site-2": {
        "name": "2공장 - 생산라인 B",
        "port": 5021,
        "label_file": os.path.join(BASE_DIR, ".current_label_site2"),
        "csv": os.path.join(BASE_DIR, "data", "net_guardian_scenario_dataset_site2.csv"),
    },
    "site-3": {
        "name": "3공장 - 생산라인 C",
        "port": 5022,
        "label_file": os.path.join(BASE_DIR, ".current_label_site3"),
        "csv": os.path.join(BASE_DIR, "data", "net_guardian_scenario_dataset_site3.csv"),
    },
}


def _get_site(site_id: str) -> dict:
    site = SITES.get(site_id)
    if site is None:
        raise HTTPException(status_code=404, detail=f"알 수 없는 사이트: {site_id} (가능한 값: {list(SITES)})")
    return site


# ── 장애 자동 수명주기 (랜덤 주입 + 조치 후 쿨다운) ──────────────────────
# 메모리에만 두는 상태라 API 서버를 재시작하면 초기화된다 (데모용으로 충분).
RANDOM_INJECT_INTERVAL_SEC = 5 * 60   # 5분마다 한 번씩 무작위 사이트에 장애 주입 시도
COOLDOWN_SEC = 60                      # 조치(해결) 직후 1분간은 그 사이트에 새 장애를 걸 수 없음
FAULT_SCENARIOS = ["B", "C", "D"]      # 정상(A)을 제외한 실제 "장애" 코드만 무작위 후보로 사용

_site_runtime: dict[str, dict] = {
    site_id: {"cooldown_until": 0.0, "fault_started_at": None} for site_id in SITES
}


def _cooldown_remaining(site_id: str) -> int:
    remaining = _site_runtime[site_id]["cooldown_until"] - time.time()
    return max(0, round(remaining))


# ── 장애 이벤트 영구 기록 ──────────────────────────────────────────────
# "네트워크 장애 추이"/"최근 이벤트"가 폴링 창(최근 N건, 실제로는 20~60초 분량 - 수집 주기가
# 0.1초라서)에서 추론되다 보니, 장애 시작 기록이 그 창을 벗어나면 화면에서 바로 사라지는
# 문제가 있었다(사용자 제보, 재현 확인). data/ 디렉터리는 이미 .gitignore로 통째로 무시되고
# 기존 CSV도 여기 쌓이므로, 같은 방식(append-only)으로 사이트별 JSONL에 영구 기록한다.
EVENTS_PATH = {site_id: os.path.join(BASE_DIR, "data", f"events_{site_id}.jsonl") for site_id in SITES}


def _record_event(site_id: str, event_type: str, scenario: str | None, elapsed_sec: float | None = None) -> None:
    event = {
        "type": event_type,
        "scenario": scenario,
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed_sec": round(elapsed_sec, 1) if elapsed_sec is not None else None,
    }
    os.makedirs(os.path.dirname(EVENTS_PATH[site_id]), exist_ok=True)
    with open(EVENTS_PATH[site_id], "a", encoding="utf-8") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")


def _read_events(site_id: str, limit: int) -> list[dict]:
    path = EVENTS_PATH[site_id]
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        lines = f.readlines()[-limit:]
    events = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # 수집기가 겹쳐 쓰는 등으로 줄이 깨지는 경우, 기존 CSV 파싱과 같은 방식으로 건너뜀
    return events


def _read_events_since(site_id: str, cutoff_timestamp: str) -> list[dict]:
    """최근 N건(count)이 아니라 실제 "지난 X시간" 같은 시간 범위 질의용 - 건수 제한(limit) 기반
    조회는 접속 중인 사이트가 많거나 테스트가 잦으면, 아직도 진행 중인 오래된 장애의 시작 기록이
    "최근 limit건" 밖으로 밀려나 24시간 집계에서 조용히 빠지는 문제가 있었다(사용자 제보, 재현
    확인 - 우분투에 오래 켜둔 인스턴스에서 전체 이벤트 수가 limit을 넘어서면서 발생). 파일 전체를
    읽어 타임스탬프로 직접 걸러내므로 건수와 무관하게 정확하다."""
    path = EVENTS_PATH[site_id]
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        lines = f.readlines()
    events = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("timestamp", "") >= cutoff_timestamp:
            events.append(ev)
    return events


async def _random_injection_loop():
    """5분마다, 현재 정상이고 쿨다운 중이 아닌 사이트 중 하나를 무작위로 골라 B/C/D 중 하나를 주입한다."""
    while True:
        await asyncio.sleep(RANDOM_INJECT_INTERVAL_SEC)
        candidates = [
            site_id
            for site_id in SITES
            if _cooldown_remaining(site_id) == 0
            and _read_current_scenario(SITES[site_id]["label_file"]) == "A"
        ]
        if not candidates:
            continue
        target = random.choice(candidates)
        fault = random.choice(FAULT_SCENARIOS)
        with open(SITES[target]["label_file"], "w") as f:
            f.write(fault)
        _site_runtime[target]["fault_started_at"] = time.time()
        _record_event(target, "fault_started", fault)

app = FastAPI(title="Net Guardian Model API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
async def _start_random_injection_loop():
    asyncio.create_task(_random_injection_loop())

if not os.path.exists(MODEL_PATH):
    raise FileNotFoundError(
        f"{MODEL_PATH} 모델 파일이 없습니다. 먼저 train_and_benchmark.py를 실행하세요."
    )
model = joblib.load(MODEL_PATH)


class PredictRequest(BaseModel):
    rtt: float = Field(..., description="왕복 지연시간 (ms)")
    loss_flag: int = Field(..., ge=0, le=1, description="패킷 유실 여부 (0 또는 1)")
    jitter: float = Field(..., description="직전 샘플 대비 RTT 변동폭 (ms)")


def build_prediction(row: dict) -> dict:
    return build_predictions_batch([row])[0]


def build_predictions_batch(rows: list[dict]) -> list[dict]:
    """여러 행을 한 번의 벡터 연산으로 예측한다. 행 하나씩 predict()/predict_proba()를
    호출하면(DataFrame 생성 + sklearn 호출 오버헤드가 행마다 반복) 200행 기준 약 4초가
    걸려 대시보드 폴링(3초 간격)을 못 따라가고 점점 뒤처지는 문제가 있었다(실측 확인:
    200행 개별 호출 ~4초 vs 한 번에 배치 ~0.1초). 모델 출력 자체는 동일하다 - 한 행씩
    넣으나 여러 행을 한 번에 넣으나 각 행의 예측 결과는 변하지 않는다."""
    if not rows:
        return []
    X = pd.DataFrame([{k: row[k] for k in FEATURES} for row in rows])
    labels = model.predict(X)
    probas = model.predict_proba(X) if hasattr(model, "predict_proba") else None
    results = []
    for i, label in enumerate(labels):
        label = int(label)
        proba = None
        if probas is not None:
            proba = {
                str(cls): round(float(p), 4)
                for cls, p in zip(model.classes_, probas[i])
            }
        info = SCENARIO_INFO[label]
        results.append({"label": label, "probabilities": proba, **info})
    return results


@app.get("/health")
def health():
    return {"status": "ok", "model": os.path.basename(MODEL_PATH), "features": FEATURES}


@app.post("/predict")
def predict(req: PredictRequest):
    return build_prediction(req.model_dump())


class ScenarioRequest(BaseModel):
    scenario: str = Field(..., description="A(정상)/B(지연)/C(유실)/D(복합) 중 하나")


def _read_current_scenario(label_file: str = CURRENT_LABEL_PATH) -> str:
    try:
        with open(label_file) as f:
            raw = f.read().strip().upper()
    except FileNotFoundError:
        raw = "A"
    return raw if raw in SCENARIO_LABEL_MAP else "A"


@app.get("/sites")
def list_sites():
    """대시보드의 사이트 선택 목록용. 각 사이트의 현재 시나리오·쿨다운 잔여시간도 같이 내려준다."""
    return {
        "sites": [
            {"id": site_id, "name": site["name"], "port": site["port"],
             "scenario": _read_current_scenario(site["label_file"]),
             "cooldown_remaining": _cooldown_remaining(site_id)}
            for site_id, site in SITES.items()
        ]
    }


@app.get("/sites/{site_id}/scenario")
def get_site_scenario(site_id: str):
    site = _get_site(site_id)
    scenario = _read_current_scenario(site["label_file"])
    return {
        "site": site_id,
        "scenario": scenario,
        "cooldown_remaining": _cooldown_remaining(site_id),
        **SCENARIO_INFO[SCENARIO_LABEL_MAP[scenario]],
    }


@app.post("/sites/{site_id}/scenario")
def set_site_scenario(site_id: str, req: ScenarioRequest):
    site = _get_site(site_id)
    scenario = req.scenario.strip().upper()
    if scenario not in SCENARIO_LABEL_MAP:
        raise HTTPException(status_code=400, detail="scenario는 A, B, C, D 중 하나여야 합니다.")
    # 정상(A)으로 되돌리는 건 언제나 허용하지만, 장애(B/C/D)를 새로 거는 건 쿨다운 중엔 막는다
    # (조치 완료 직후 1분간은 자동이든 수동이든 이 사이트에 장애가 걸리지 않아야 하므로).
    remaining = _cooldown_remaining(site_id)
    if scenario != "A" and remaining > 0:
        raise HTTPException(
            status_code=409,
            detail=f"{site['name']}은(는) 방금 조치가 완료되어 {remaining}초 동안 장애를 주입할 수 없습니다.",
        )
    old_scenario = _read_current_scenario(site["label_file"])
    with open(site["label_file"], "w") as f:
        f.write(scenario)
    if scenario == old_scenario:
        pass  # 같은 상태로 다시 쓴 경우(변화 없음) - 이벤트를 기록하지 않는다
    elif scenario == "A":
        started_at = _site_runtime[site_id]["fault_started_at"]
        elapsed = (time.time() - started_at) if started_at else None
        _record_event(site_id, "recovered", old_scenario, elapsed)
    else:
        _record_event(site_id, "fault_started", scenario)
    _site_runtime[site_id]["fault_started_at"] = None if scenario == "A" else time.time()
    return {"site": site_id, "scenario": scenario, "cooldown_remaining": remaining,
            **SCENARIO_INFO[SCENARIO_LABEL_MAP[scenario]]}


@app.post("/sites/{site_id}/resolve")
def resolve_site_fault(site_id: str):
    """초동 조치 체크리스트를 전부 완료했을 때 호출 - 정상(A)로 되돌리고 1분 쿨다운을 시작한다."""
    site = _get_site(site_id)
    old_scenario = _read_current_scenario(site["label_file"])
    with open(site["label_file"], "w") as f:
        f.write("A")
    if old_scenario != "A":
        started_at = _site_runtime[site_id]["fault_started_at"]
        elapsed = (time.time() - started_at) if started_at else None
        _record_event(site_id, "recovered", old_scenario, elapsed)
    _site_runtime[site_id]["cooldown_until"] = time.time() + COOLDOWN_SEC
    _site_runtime[site_id]["fault_started_at"] = None
    return {"site": site_id, "scenario": "A", "cooldown_remaining": COOLDOWN_SEC, **SCENARIO_INFO[0]}


@app.get("/sites/{site_id}/guide")
def site_guide(site_id: str):
    """지연/유실/복합 장애를 7가지 세부 사례(backend/fault_tiers.py)로 나눠, 지금 이 사이트의
    실측값(최근 RTO초과비율, 장애 경과시간)에 맞는 사례 하나를 추천한다. 근거는
    backend/docs/장애대응_안전기준_조사.md 참고."""
    site = _get_site(site_id)
    scenario = _read_current_scenario(site["label_file"])

    recent_df = pd.DataFrame(columns=["rtt", "loss_flag"])
    if os.path.exists(site["csv"]):
        recent_df = pd.read_csv(site["csv"], on_bad_lines="skip").tail(50)[["rtt", "loss_flag"]]

    started_at = _site_runtime[site_id].get("fault_started_at")
    fault_elapsed = (time.time() - started_at) if started_at else None

    case_id = fault_tiers.classify_case(scenario, recent_df, fault_elapsed)
    case = fault_tiers.get_case(case_id)
    if not case:
        raise HTTPException(status_code=404, detail="현재 장애가 없어 추천할 가이드가 없습니다.")
    return {"site": site_id, "scenario": scenario, "case_id": case_id, **case}


@app.get("/scenario")
def get_scenario():
    """사이트 구분 없던 시절과의 하위 호환용. site-1과 동일하다."""
    return get_site_scenario("site-1")


@app.post("/scenario")
def set_scenario(req: ScenarioRequest):
    """사이트 구분 없던 시절과의 하위 호환용. site-1과 동일하다."""
    return set_site_scenario("site-1", req)


def _load_demo_telemetry(n: int) -> pd.DataFrame:
    per_scenario = max(1, n // len(DEMO_SCENARIO_FILES))
    frames = []
    for label, fname in DEMO_SCENARIO_FILES.items():
        path = os.path.join(DEMO_DATA_DIR, fname)
        if not os.path.exists(path):
            continue
        temp_df = pd.read_csv(
            path, header=None, names=["timestamp", "rtt", "loss_flag", "is_abnormal_flag"]
        )
        temp_df["timestamp"] = pd.to_datetime(temp_df["timestamp"])
        temp_df = temp_df.sort_values("timestamp").reset_index(drop=True)
        temp_df["rtt"] = pd.to_numeric(temp_df["rtt"], errors="coerce")
        temp_df["jitter"] = temp_df["rtt"].diff().abs().fillna(0.0)
        temp_df["true_label"] = label
        frames.append(temp_df.tail(per_scenario))
    if not frames:
        return pd.DataFrame(columns=["timestamp", "rtt", "loss_flag", "jitter", "true_label"])
    return pd.concat(frames, ignore_index=True)


class CopilotChatRequest(BaseModel):
    query: str = Field(..., description="운영자 질문")
    current_fault: str | None = Field(None, description="현재 진단 상태 코드 (A/B/C/D), 있으면 검색 정확도 향상")
    rtt: float | None = Field(None, description="질문 시점의 실측 RTT(ms) - 있으면 답변에 반영")
    loss_flag: int | None = Field(None, description="질문 시점의 실측 손실 플래그(0/1)")
    jitter: float | None = Field(None, description="질문 시점의 실측 Jitter(ms)")
    confidence: float | None = Field(None, description="질문 시점의 AI 진단 신뢰도(0~1)")


@app.post("/api/copilot/chat")
async def copilot_chat(req: CopilotChatRequest):
    if not COPILOT_AVAILABLE:
        # 실시간 진단 경로와 무관한 보조 기능이므로, 로드 실패는 503으로만 알리고
        # 나머지 엔드포인트(/predict, /telemetry/latest, /scenario)는 정상 동작한다.
        raise HTTPException(
            status_code=503,
            detail=f"코파일럿을 사용할 수 없습니다: {COPILOT_IMPORT_ERROR}",
        )
    readings = {
        "rtt": req.rtt,
        "loss_flag": req.loss_flag,
        "jitter": req.jitter,
        "confidence": req.confidence,
    }
    return await copilot_module.answer_query(req.query, req.current_fault, readings)


@app.get("/api/copilot/guides")
def copilot_guides():
    """지식베이스 문서 4개를 한 번에 반환 (매뉴얼 브라우저 화면용, 검색/LLM 없이 결정론적 조회)."""
    if not COPILOT_AVAILABLE:
        raise HTTPException(
            status_code=503,
            detail=f"코파일럿을 사용할 수 없습니다: {COPILOT_IMPORT_ERROR}",
        )
    return {"documents": copilot_module.DOCUMENTS, "meta": copilot_module.KB_META}


@app.get("/api/copilot/guide/{scenario}")
def copilot_guide(scenario: str):
    if not COPILOT_AVAILABLE:
        raise HTTPException(
            status_code=503,
            detail=f"코파일럿을 사용할 수 없습니다: {COPILOT_IMPORT_ERROR}",
        )
    doc = copilot_module.get_guide_for_scenario(scenario)
    if not doc:
        raise HTTPException(status_code=404, detail="해당 시나리오의 매뉴얼을 찾을 수 없습니다.")
    return doc


def _stats_summary(csv_path: str) -> dict:
    """실제 수집 CSV 전체를 집계한 누적 통계 (지어낸 수치 없이, 저장된 데이터 그대로 계산)."""
    if not os.path.exists(csv_path):
        return {"source": "demo", "total_count": 0, "by_label": {}, "avg_rtt": None,
                "first_timestamp": None, "last_timestamp": None}

    # 수집기가 겹쳐 실행되는 등으로 줄이 깨지는 경우가 있어, 깨진 줄은 버리고 나머지로 계속 진행한다
    # (한두 줄 깨졌다고 이 사이트의 통계 전체를 못 보여주는 것보다 낫다).
    df = pd.read_csv(csv_path, on_bad_lines="skip")
    if df.empty:
        return {"source": "live", "total_count": 0, "by_label": {}, "avg_rtt": None,
                "first_timestamp": None, "last_timestamp": None}

    by_label = {
        SCENARIO_INFO[label]["name_ko"]: int((df["label"] == label).sum())
        for label in SCENARIO_INFO
    }
    return {
        "source": "live",
        "total_count": int(len(df)),
        "by_label": by_label,
        "avg_rtt": round(float(df["rtt"].mean()), 1),
        "first_timestamp": str(df["timestamp"].iloc[0]),
        "last_timestamp": str(df["timestamp"].iloc[-1]),
    }


def _tail_csv_rows(csv_path: str, n: int) -> list[dict[str, str]]:
    """CSV 전체를 매번 pandas로 재파싱하지 않고, 파일 끝에서부터 필요한 n줄만 읽는다.
    수집이 몇 주씩 누적되어 파일이 커지면 "전체 재파싱"이 점점 느려져서 3초 폴링을
    못 따라가고 대시보드가 몇 분씩 뒤처지는 문제가 있었다(사용자 VM에서 재현 확인 -
    수집기 CSV는 실시간인데 API 응답만 묵은 데이터를 반환). 같은 "깨진 줄은 건너뛴다"
    동작(기존 on_bad_lines='skip')을 필드 개수 비교로 재현한다."""
    with open(csv_path, "rb") as f:
        header = f.readline().decode("utf-8").strip().split(",")
        header_end = f.tell()
        f.seek(0, os.SEEK_END)
        pos = f.tell()
        buf = b""
        while pos > header_end and buf.count(b"\n") <= n:
            step = min(65536, pos - header_end)
            pos -= step
            f.seek(pos)
            buf = f.read(step) + buf

    lines = [ln for ln in buf.decode("utf-8", errors="ignore").split("\n") if ln.strip()]
    rows = []
    for line in lines[-n:]:
        fields = line.split(",")
        if len(fields) != len(header):
            continue  # 수집기가 겹쳐 쓰는 등으로 깨진 줄은 건너뛴다 (기존 on_bad_lines='skip'과 동일)
        row = dict(zip(header, fields))
        if "label" in row:
            row["true_label"] = row.pop("label")
        rows.append(row)
    return rows


def _telemetry_latest(csv_path: str, n: int) -> dict:
    if os.path.exists(csv_path):
        rows: list[dict] = _tail_csv_rows(csv_path, n)
        source = "live"
    else:
        df = _load_demo_telemetry(n)
        source = "demo"
        rows = df.to_dict("records") if not df.empty else []

    if not rows:
        return {"source": source, "points": []}

    typed_rows = [
        {
            "timestamp": str(row["timestamp"]),
            "rtt": float(row["rtt"]),
            "loss_flag": int(float(row["loss_flag"])),
            "jitter": float(row["jitter"]),
            "true_label": row.get("true_label"),
        }
        for row in rows
    ]
    preds = build_predictions_batch(typed_rows)
    points = [
        {
            "timestamp": typed["timestamp"],
            "rtt": typed["rtt"],
            "loss_flag": typed["loss_flag"],
            "jitter": typed["jitter"],
            "true_label": int(float(typed["true_label"])) if typed["true_label"] not in (None, "") else None,
            "predicted": pred,
        }
        for typed, pred in zip(typed_rows, preds)
    ]
    return {"source": source, "points": points}


@app.get("/sites/{site_id}/events")
def site_events(site_id: str, limit: int = 50):
    """이 사이트의 장애 발생/복구 이벤트 영구 기록(폴링 창 크기와 무관, 백엔드가 직접 기록한 것).
    복구(recovered) 이벤트의 elapsed_sec는 그 장애가 실제로 지속된 초(실측, 재추정 아님)."""
    _get_site(site_id)
    return {"site": site_id, "events": _read_events(site_id, limit)}


@app.get("/events")
def all_events(limit: int = 50, hours: float | None = None):
    """3개 사이트의 이벤트를 합쳐 시간순으로 반환 - 종합 관제/이벤트 이력처럼 전체를 한 번에
    보여줘야 하는 화면이 사이트마다 따로 호출하지 않도록 하는 편의 엔드포인트.

    hours가 주어지면 "최근 limit건"이 아니라 실제 "지난 hours시간" 전체를 반환한다(건수 제한
    없음) - 예: 장애유형 분포(최근 24시간) 집계처럼 "그 시간 동안 실제로 몇 건이었는가"를 정확히
    답해야 하는 화면 전용. limit 기반 조회는 여전히 "최근 이벤트" 같은 짧은 활동 피드에 쓰인다."""
    if hours is not None:
        cutoff = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - hours * 3600))
        merged = [
            {"site": site_id, **ev}
            for site_id in SITES
            for ev in _read_events_since(site_id, cutoff)
        ]
        merged.sort(key=lambda e: e["timestamp"])
        return {"events": merged}
    merged = [
        {"site": site_id, **ev}
        for site_id in SITES
        for ev in _read_events(site_id, limit)
    ]
    merged.sort(key=lambda e: e["timestamp"])
    return {"events": merged[-limit:]}


@app.get("/sites/{site_id}/stats/summary")
def site_stats_summary(site_id: str):
    return _stats_summary(_get_site(site_id)["csv"])


@app.get("/sites/{site_id}/telemetry/latest")
def site_telemetry_latest(site_id: str, n: int = 50):
    return _telemetry_latest(_get_site(site_id)["csv"], n)


@app.get("/stats/summary")
def stats_summary():
    """사이트 구분 없던 시절과의 하위 호환용. site-1과 동일하다."""
    return site_stats_summary("site-1")


@app.get("/telemetry/latest")
def telemetry_latest(n: int = 50):
    """사이트 구분 없던 시절과의 하위 호환용. site-1과 동일하다."""
    return site_telemetry_latest("site-1", n)
