import { createRouter, createWebHistory, type RouteLocationRaw } from 'vue-router'
import { useAuthStore } from '@/stores/auth'

declare module 'vue-router' {
  interface RouteMeta {
    /** Страница без шапки (вход). */
    bare?: boolean
    /** Нужен вход. */
    requiresAuth?: boolean
    /** Нужно хотя бы одно из прав. */
    permissions?: string[]
    title?: string
  }
}

// Разделы админки по макету. Те, что появятся на следующих этапах, ведут на заглушку.
const ADMIN_PAGES: Record<string, () => Promise<unknown>> = {
  'admin-users': () => import('@/pages/admin/UsersPage.vue'),
  'admin-roles': () => import('@/pages/admin/RolesPage.vue'),
  'admin-sources': () => import('@/pages/admin/SourcesPage.vue'),
  'admin-documents': () => import('@/pages/admin/DocumentsPage.vue'),
  'admin-graph': () => import('@/pages/admin/GraphPage.vue'),
  'admin-contradictions': () => import('@/pages/admin/ContradictionsPage.vue'),
  'admin-epoz': () => import('@/pages/epoz/EpozAdminPage.vue'),
}

export const ADMIN_SECTIONS = [
  { group: 'Доступ', name: 'admin-users', path: 'users', title: 'Пользователи и группы', icon: 'users', permissions: ['admin.users'] },
  { group: 'Доступ', name: 'admin-roles', path: 'roles', title: 'Роли и права', icon: 'shield', permissions: ['admin.roles'] },
  { group: 'Документы', name: 'admin-sources', path: 'sources', title: 'Источники', icon: 'db', permissions: ['admin.integrations'] },
  { group: 'Документы', name: 'admin-documents', path: 'documents', title: 'Коллекции и документы', icon: 'doc', permissions: ['admin.integrations'] },
  { group: 'Документы', name: 'admin-graph', path: 'graph', title: 'Граф знаний', icon: 'split', permissions: ['admin.integrations'] },
  { group: 'Документы', name: 'admin-epoz', path: 'epoz', title: 'ЕПоЗ', icon: 'shield', permissions: ['epoz.manage'] },
  { group: 'Документы', name: 'admin-contradictions', path: 'contradictions', title: 'Поиск противоречий', icon: 'warn', permissions: ['admin.integrations'] },
  { group: 'Система', name: 'admin-audit', path: 'audit', title: 'Журнал аудита', icon: 'list', permissions: ['audit.view'], stage: 7 },
  { group: 'Система', name: 'admin-health', path: 'health', title: 'Состояние системы', icon: 'cpu', permissions: ['admin.integrations'], stage: 7 },
  { group: 'Система', name: 'admin-api-keys', path: 'api-keys', title: 'API-ключи', icon: 'key', permissions: ['admin.integrations'], stage: 7 },
  { group: 'Система', name: 'admin-skills', path: 'skills', title: 'Навыки', icon: 'puzzle', permissions: ['admin.roles'], stage: 7 },
] as const

export const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/epoz/integration/open', name: 'epoz-integration', component: () => import('@/pages/epoz/EpozCheckPage.vue'), meta: { bare: true, title: 'Проверка ЕПоЗ' } },
    { path: '/login', name: 'login', component: () => import('@/pages/LoginPage.vue'), meta: { bare: true, title: 'Вход' } },
    { path: '/', name: 'search', component: () => import('@/pages/SearchPage.vue'), meta: { permissions: ['search.common'], title: 'Поиск' } },
    { path: '/documents', name: 'documents', component: () => import('@/pages/DocumentsPage.vue'), meta: { permissions: ['search.common', 'documents.view'], title: 'Документы' } },
    { path: '/documents/:id(\\d+)', name: 'document', component: () => import('@/pages/DocumentViewPage.vue'), meta: { permissions: ['search.common', 'documents.view'], title: 'Документ' } },
    { path: '/epoz-check', name: 'epoz-check', component: () => import('@/pages/epoz/EpozCheckPage.vue'), meta: { requiresAuth: true, permissions: ['skill.epoz_check.use'], title: 'Проверка ЕПоЗ' } },
    { path: '/contradictions', name: 'contradictions', component: () => import('@/pages/ContradictionsPage.vue'), meta: { requiresAuth: true, permissions: ['contradictions.view'], title: 'Противоречия' } },
    {
      path: '/admin',
      component: () => import('@/layouts/AdminLayout.vue'),
      meta: { requiresAuth: true },
      children: [
        { path: '', name: 'admin', redirect: () => firstAdminSection() },
        ...ADMIN_SECTIONS.map((s) => ({
          path: s.path,
          name: s.name,
          component: ADMIN_PAGES[s.name] ?? (() => import('@/pages/PlaceholderPage.vue')),
          props: 'stage' in s ? { title: s.title, stage: s.stage, embedded: true } : undefined,
          meta: { requiresAuth: true, permissions: [...s.permissions], title: s.title },
        })),
        {
          path: 'sources/:id(\\d+)',
          name: 'admin-source',
          component: () => import('@/pages/admin/SourcePage.vue'),
          meta: { requiresAuth: true, permissions: ['admin.integrations'], title: 'Источник' },
        },
        {
          path: 'documents/:id(\\d+)',
          name: 'admin-document',
          component: () => import('@/pages/admin/DocumentPage.vue'),
          meta: { requiresAuth: true, permissions: ['admin.integrations'], title: 'Документ' },
        },
      ],
    },
    { path: '/forbidden', name: 'forbidden', component: () => import('@/pages/ForbiddenPage.vue'), meta: { title: 'Нет доступа' } },
    { path: '/:pathMatch(.*)*', name: 'not-found', component: () => import('@/pages/NotFoundPage.vue'), meta: { title: 'Страница не найдена' } },
  ],
})

function firstAdminSection(): RouteLocationRaw {
  const auth = useAuthStore()
  const s = ADMIN_SECTIONS.find((x) => auth.can(...x.permissions))
  return s ? { name: s.name } : { name: 'forbidden' }
}

router.beforeEach(async (to) => {
  if (to.name === 'epoz-integration') return true
  const auth = useAuthStore()
  await auth.bootstrap()
  if (to.name === 'login') {
    return auth.isGuest ? true : { name: 'search' }
  }
  const needsLogin = to.matched.some((r) => r.meta.requiresAuth)
  if (auth.isGuest && (needsLogin || !auth.me?.guest_mode_enabled)) {
    return { name: 'login', query: to.fullPath !== '/' ? { next: to.fullPath } : {} }
  }
  const perms = to.meta.permissions
  if (perms && !auth.can(...perms)) {
    if (auth.isGuest) return { name: 'login', query: { next: to.fullPath } }
    return { name: 'forbidden' }
  }
  return true
})

router.afterEach((to) => {
  document.title = to.meta.title ? `${to.meta.title} — Поиск по документам` : 'Поиск по документам'
})
