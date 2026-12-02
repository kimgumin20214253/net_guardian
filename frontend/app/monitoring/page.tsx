"use client";

import { Suspense, useState } from "react";
import { useSearchParams } from "next/navigation";
import { useSharedMultiSiteTelemetry } from "@/lib/MultiSiteTelemetryContext";
import { SCENARIO_NAME_KO, SCENARIO_BADGE, SCENARIO_DOT } from "@/lib/scenarioStyles";
import TrafficChart from "@/components/TrafficChart";
import type { SiteId, TelemetryPoint } from "@/lib/api";

const POINT_COUNT_OPTIONS = [50, 100, 200];
const VALID_SITE_IDS: SiteId[] = ["site-1", "site-2", "site-3"];

// useSearchParams()(?site= 읽기)는 Suspense 경계 안에서만 프리렌더링 가능하므로 내부 컴포넌트로 분리.
export default function MonitoringPage() {
  return (
    <Suspense fallback={<main className="p-8 text-sm text-slate-400">불러오는 중입니다.</main>}>
      <MonitoringPageInner />
    </Suspense>
  );
}

function MonitoringPageInner() {
  // 레이아웃이 이미 받아온 데이터를 공유한다 - "최근 N건"은 그 안에서 화면에 보여줄 범위만 자른다.
  const { sites, error } = useSharedMultiSiteTelemetry();
  const [pointCount, setPointCount] = useState(50);
  const [activeSiteId, setActiveSiteId] = useState<SiteId | null>(null);
  // 종합 관제 화면의 "모니터링 →" 버튼이 /monitoring?site=site-2 식으로 넘어오면, 사용자가
  // 아직 직접 탭을 누르지 않았을 때만(activeSiteId가 null일 때만) 그 사이트를 기본 선택한다.
  const siteParam = useSearchParams().get("site");
  const linkedSiteId = VALID_SITE_IDS.includes(siteParam as SiteId) ? (siteParam as SiteId) : null;

  const resolvedSiteId = activeSiteId ?? linkedSiteId ?? sites?.[0]?.info.id ?? null;
  const activeSite = (sites ?? []).find((s) => s.info.id === resolvedSiteId) ?? null;
  const livePoints = (activeSite?.telemetry?.points ?? []).slice(-pointCount);

  // 일시정지 - 공유 폴링(다른 화면)은 계속 돌리고, 이 화면의 그래프에 보여줄 배열만 그 순간
  // 상태로 얼려둔다. 재개하면 다시 실시간 배열을 보여준다.
  const [paused, setPaused] = useState(false);
  const [frozenPoints, setFrozenPoints] = useState<TelemetryPoint[] | null>(null);
  const points = paused && frozenPoints ? frozenPoints : livePoints;
  const latest = points[points.length - 1];

  function togglePause() {
    if (paused) {
      setPaused(false);
      setFrozenPoints(null);
    } else {
      setFrozenPoints(livePoints);
      setPaused(true);
    }
  }

  // 사이트 비교 - 같은 화면에 다른 사이트의 그래프를 나란히 하나 더 보여준다(시간축을 억지로
  // 합치면 두 사이트의 실제 수신 시각이 다를 수 있어 왜곡되므로, 하나의 차트에 겹치지 않고
  // 별도 차트로 둔다).
  const [compareSiteId, setCompareSiteId] = useState<SiteId | "none">("none");
  const compareSite = compareSiteId !== "none" ? (sites ?? []).find((s) => s.info.id === compareSiteId) ?? null : null;
  const comparePoints = compareSite ? (compareSite.telemetry?.points ?? []).slice(-pointCount) : null;

  return (
    <main className="p-8 text-slate-100">
      <h1 className="mb-2 text-2xl font-bold text-white">📡 실시간 모니터링</h1>
      <p className="mb-6 text-sm text-slate-400">
        RTT · 손실 · 지터 추이를 3초 간격으로 갱신합니다. 그래프가 요동치기 시작하면 장애가
        진행 중이라는 뜻이며, 정확한 장애 유형은 사이트 배지(실제 주입된 시나리오 기준)를
        확인하세요.
      </p>

      {error && (
        <div className="mb-6 rounded-md border-l-4 border-red-500 bg-red-500/10 p-4 text-red-300">
          {error}
        </div>
      )}

      {/* 사이트 전환 + 최근 측정값 + 데이터 수신 상태 */}
      <div className="mb-4 flex flex-wrap items-center justify-between gap-3 rounded-lg bg-slate-800 p-4 ring-1 ring-slate-700">
        <div className="flex gap-1 rounded-md bg-slate-900 p-1 ring-1 ring-slate-700">
          {(sites ?? []).map((site) => (
            <button
              key={site.info.id}
              onClick={() => setActiveSiteId(site.info.id)}
              className={`flex items-center gap-1.5 rounded px-3 py-1.5 text-sm font-medium transition ${
                resolvedSiteId === site.info.id ? "bg-blue-600 text-white" : "text-slate-400 hover:text-slate-200"
              }`}
            >
              <span className={`h-1.5 w-1.5 rounded-full ${SCENARIO_DOT[site.info.scenario]}`} />
              {site.info.name}
            </button>
          ))}
        </div>

        <div className="flex items-center gap-3">
          {activeSite && (
            <span className={`rounded-full px-2.5 py-1 text-xs font-medium ${SCENARIO_BADGE[activeSite.info.scenario]}`}>
              {SCENARIO_NAME_KO[activeSite.info.scenario]}
            </span>
          )}
          <span className="text-xs text-slate-500">
            {activeSite?.telemetry?.source === "live" ? "🟢 실시간 수신 중" : activeSite?.telemetry?.source === "demo" ? "⚪ 데모 데이터" : "-"}
          </span>
          <div className="flex gap-1 rounded-md bg-slate-900 p-1 ring-1 ring-slate-700">
            {POINT_COUNT_OPTIONS.map((n) => (
              <button
                key={n}
                onClick={() => setPointCount(n)}
                className={`rounded px-2.5 py-1 text-xs font-medium transition ${
                  pointCount === n ? "bg-slate-700 text-white" : "text-slate-400 hover:text-slate-200"
                }`}
              >
                최근 {n}건
              </button>
            ))}
          </div>
          <button
            onClick={togglePause}
            className={`rounded-md px-3 py-1.5 text-xs font-medium ring-1 transition ${
              paused ? "bg-amber-500/10 text-amber-400 ring-amber-500/30" : "bg-slate-900 text-slate-300 ring-slate-700 hover:text-slate-100"
            }`}
          >
            {paused ? "⏸ 일시정지됨 · 재개" : "⏸ 측정 일시정지"}
          </button>
          <select
            value={compareSiteId}
            onChange={(e) => setCompareSiteId(e.target.value as SiteId | "none")}
            className="rounded-md border border-slate-600 bg-slate-900 px-2 py-1.5 text-xs text-slate-200"
          >
            <option value="none">비교 사이트 없음</option>
            {(sites ?? []).filter((s) => s.info.id !== resolvedSiteId).map((s) => (
              <option key={s.info.id} value={s.info.id}>
                비교: {s.info.name}
              </option>
            ))}
          </select>
        </div>
      </div>

      {!sites && <p className="text-sm text-slate-400">사이트 목록을 불러오는 중입니다.</p>}

      {latest && (
        <div className="mb-4 grid grid-cols-3 gap-4">
          {[
            { label: "RTT", value: `${latest.rtt.toFixed(1)}ms` },
            { label: "Packet Loss", value: String(latest.loss_flag) },
            { label: "Jitter", value: `${latest.jitter.toFixed(1)}ms` },
          ].map((m) => (
            <div key={m.label} className="rounded-lg bg-slate-800 p-4 text-center ring-1 ring-slate-700">
              <p className="text-xs text-slate-500">{m.label}</p>
              <p className="mt-1 text-xl font-bold text-slate-100">{m.value}</p>
            </div>
          ))}
        </div>
      )}

      {sites && (
        <TrafficChart
          points={points}
          injectionTime={activeSite?.lastInjectionTime ?? null}
          syncId="traffic-main"
          onBrushChange={() => {
            // 실시간 폴링 중엔 3초마다 데이터 배열이 통째로 바뀌어 드래그 중간에 선택 구간이
            // 흐트러지므로, Brush를 건드리는 순간 자동으로 일시정지해서 구간이 유지되게 한다.
            if (!paused) togglePause();
          }}
        />
      )}

      {compareSite && comparePoints && (
        <div className="mt-6">
          <h2 className="mb-2 text-sm font-semibold text-slate-300">
            비교: {compareSite.info.name}{" "}
            <span className={`ml-2 rounded-full px-2 py-0.5 text-xs font-medium ${SCENARIO_BADGE[compareSite.info.scenario]}`}>
              {SCENARIO_NAME_KO[compareSite.info.scenario]}
            </span>
          </h2>
          <p className="mb-2 text-[11px] text-slate-500">
            두 사이트는 수신 시각이 서로 다를 수 있어 하나의 그래프에 겹치지 않고 따로 표시합니다.
          </p>
          <TrafficChart
            points={comparePoints}
            injectionTime={compareSite.lastInjectionTime ?? null}
            syncId="traffic-compare"
            onBrushChange={() => {
              if (!paused) togglePause();
            }}
          />
        </div>
      )}
    </main>
  );
}
