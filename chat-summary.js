// Present only the part of the saved workbench summary requested in chat.
function recommendationStatus(report) {
  const { all_pass: scores, attribution } = report.overview
  const notes = []
  if (report.state === 'queued') notes.push('本轮正在排队。')
  if (report.state === 'failed') notes.push('本轮执行失败。')
  if (scores.pending) {
    notes.push(`评分已完成 ${scores.total - scores.pending}/${scores.total} 题，仍有 ${scores.pending} 题未完成评分。`)
  }
  if (attribution.diagnosed < attribution.eligible || report.diagnosis_errors) {
    notes.push(`已归因 ${attribution.diagnosed}/${attribution.eligible} 题。`)
    if (report.diagnosis_errors) notes.push(`归因失败 ${report.diagnosis_errors} 题。`)
    if (report.state === 'running' && attribution.eligible > attribution.diagnosed + report.diagnosis_errors) {
      notes.push('还有题目等待归因或正在归因。')
    }
  }
  return notes.join('')
}

function recommendations(report, detailed, target) {
  const { groups, unresolved, unclassified } = report.recommendations
  const sections = []
  const status = recommendationStatus(report)
  if (status) sections.push(status)
  const selected = []
  for (const { stage, actions } of groups) {
    const matches = actions.filter(action => !target || stage === target || action.title === target)
    if (!matches.length) continue
    const items = matches.map(action => {
      if (!detailed) return '- ' + action.title
      return `- ${action.title}\n  - 涉及题号：${action.questions.join('、')}\n  - 建议改动：${action.change}\n  - 回归验证：${action.check}`
    })
    selected.push(`${selected.length + 1}. ${stage}：\n${items.join('\n')}`)
  }
  if (selected.length) {
    if (status) sections.push('以下建议来自已完成的归因。')
    sections.push(selected.join('\n'))
  } else if (target) {
    sections.push(`已生成的建议中没有匹配「${target}」的条目。`)
  } else if (!status && !unresolved.length && !unclassified.length) {
    sections.push('本轮暂无可用于提出优化建议的失败归因。')
  }
  if (!target && unresolved.length) sections.push(detailed ? '待核题号：' + unresolved.join('、') : `有 ${unresolved.length} 道题的归因待核。`)
  if (!target && unclassified.length) sections.push(detailed
    ? unclassified.map(item => `待归类：第 ${item.question} 题 · ${item.stage} · ${item.reason}`).join('\n')
    : `有 ${unclassified.length} 条归因待归类。`)
  return '**优化建议**\n\n' + sections.join('\n\n')
}

function metrics(report, name) {
  const { all_pass: scores, attribution } = report.overview
  const progress = scores.pending ? `评分已完成 ${scores.total - scores.pending}/${scores.total} 题。` : ''
  if (name === '通过率' || name === '整体通过率') {
    const rate = scores.rate == null ? '暂无数据' : (scores.rate * 100).toFixed(2) + '%'
    return progress + `${scores.pending ? '截至目前，' : ''}全项通过 ${scores.passed} 题，共 ${scores.total} 题，${scores.pending ? '当前占比' : '通过率'} ${rate}。`
  }
  if (name === '待核题数') return progress + `有 ${scores.review} 道题含待核评分。`
  if (name === '失败原因分布') return { ...attribution, diagnosis_errors: report.diagnosis_errors, state: report.state }
  const rows = name ? report.rows.filter(row => row.name.replace(/（辅助指标）$/, '') === name.replace(/（辅助指标）$/, '')) : report.rows
  if (!rows.length) return '未找到该指标。可查询：' + ['通过率', '待核题数', '失败原因分布', ...report.rows.map(row => row.name)].join('、')
  const result = { state: report.state, finished_cases: scores.total - scores.pending, total: scores.total, metrics: rows }
  if (!name) result.all_pass = scores
  return result
}

export function chatSummary(report, { topic, metric, target, details }) {
  if (topic === 'metrics' || (!topic && metric)) return metrics(report, metric)
  return recommendations(report, topic === 'recommendation_details' || (!topic && (details || target)), target)
}
