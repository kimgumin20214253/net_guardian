/** 실시간 모니터링 그래프에서, 화면에 "현재 수치"로 찍히는 3초 폴링 시점들만 점으로 표시하기
 *  위한 헬퍼. 실제 폴링이 일어난 정확한 순간은 따로 기록하지 않으므로(프론트에서 3초마다
 *  "최신값 줘"라고 물어볼 뿐), 가장 최근 시각을 기준으로 거꾸로 3초 간격마다 하나씩 짚어
 *  근사한다 - 수집 자체는 0.1초 간격이라 매 초마다 여러 샘플이 겹치므로, 그 초의 마지막
 *  샘플을 그 초의 대표값으로 삼는다. */
export function pickPollDotIndices(timestamps: string[], stepSec = 3): Set<number> {
  const marked = new Set<number>();
  if (timestamps.length === 0) return marked;

  const toSec = (t: string) => {
    const clock = t.length > 8 ? t.slice(-8) : t; // "YYYY-MM-DD HH:MM:SS" 또는 이미 "HH:MM:SS"
    const [h, m, s] = clock.split(":").map(Number);
    if ([h, m, s].some(Number.isNaN)) return null;
    return h * 3600 + m * 60 + s;
  };

  // 같은 초(1초 단위 타임스탬프)에 여러 샘플이 있을 수 있으니, 그 초의 마지막 인덱스만 후보로 남긴다.
  const lastIndexOfSecond = new Map<number, number>();
  timestamps.forEach((t, i) => {
    const sec = toSec(t);
    if (sec !== null) lastIndexOfSecond.set(sec, i);
  });

  const lastSec = toSec(timestamps[timestamps.length - 1]);
  if (lastSec === null) return marked;

  for (const [sec, idx] of lastIndexOfSecond) {
    if ((lastSec - sec) % stepSec === 0) marked.add(idx);
  }
  return marked;
}
