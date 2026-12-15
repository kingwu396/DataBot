export const activeStatuses = [
  'pending',
  'running',
  'recognizing',
  'analyzing',
  'rewriting',
  'backing_up',
  'stopping',
]
export const statusLabels = {
  completed: '已完成',
  partial: '部分识别',
  failed: '分析失败',
  cancelled: '已停止',
  stopping: '正在停止',
  active: '进行中',
}
export const groupOf = (item) => (activeStatuses.includes(item.status) ? 'active' : item.status)
export const size = (n) => (n >= 1048576 ? `${(n / 1048576).toFixed(1)} MiB` : `${(n / 1024).toFixed(1)} KiB`)
const date = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai',
  year: 'numeric',
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  hourCycle: 'h23',
})
export const formatDate = (iso) => date.format(new Date(iso)).replaceAll('/', '-')
