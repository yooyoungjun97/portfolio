export const won = (n: number) => `${(Math.round(n) || 0).toLocaleString('ko-KR')}원` // || 0: -0원 방지
// 1원 미만 코인 대비, 100원 미만 가격은 소수점 표시
export const price = (n: number) => `${n.toLocaleString('ko-KR', { maximumFractionDigits: n < 100 ? 4 : 0 })}원`
export const signedWon = (n: number) => `${n > 0 ? '+' : ''}${won(n)}`
export const pct = (n: number | null) => (n === null ? '–' : `${n > 0 ? '+' : ''}${n.toFixed(2)}%`)
export const qty = (n: number) => n.toLocaleString('ko-KR', { maximumFractionDigits: 8 })
// 국내 관례: 상승 빨강, 하락 파랑
export const tone = (n: number) => (n > 0 ? 'up' : n < 0 ? 'down' : '')
