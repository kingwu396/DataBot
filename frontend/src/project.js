// The URL fixes the workspace for the page lifetime, including polling and downloads.
// Different tabs can use different projects without sharing a mutable active project.
export const projectId = new URLSearchParams(location.search).get('project') ?? 'default'
export function projectUrl(path) {
  if (projectId === 'default' || path.startsWith('/api/projects')) return path
  const url = new URL(path, location.origin)
  url.searchParams.set('project', projectId)
  return url.pathname + url.search
}

export function switchProject(id, page = 'overview') {
  if (id === projectId) location.hash = page
  else location.assign('/' + (id === 'default' ? '' : '?project=' + encodeURIComponent(id)) + '#' + page)
}
