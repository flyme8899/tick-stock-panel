import js from '@eslint/js'
import globals from 'globals'
import reactHooks from 'eslint-plugin-react-hooks'
import tseslint from 'typescript-eslint'

const FETCH_MESSAGE = '禁止在 src/lib/api/core.ts 之外直接调用全局 fetch；请使用 @/lib/api 的 request() / requestRaw() / api.*'
const LOCAL_STORAGE_MESSAGE = '禁止在 src/lib/storage.ts 之外直接访问 localStorage；请通过 @/lib/storage 的集中封装读写'

const FETCH_BAN = {
  globals: [{ name: 'fetch', message: FETCH_MESSAGE }],
  properties: [
    { object: 'window', property: 'fetch', message: FETCH_MESSAGE },
    { object: 'globalThis', property: 'fetch', message: FETCH_MESSAGE },
    { object: 'self', property: 'fetch', message: FETCH_MESSAGE },
    { object: 'global', property: 'fetch', message: FETCH_MESSAGE },
  ],
  // 防绕过: 禁止 self/global 等属性访问、计算属性 ['fetch']、解构/赋值别名、以及全局对象的 .fetch() 调用。
  // 只针对全局对象（window/globalThis/self/global），不误伤业务对象自己的 .fetch() 方法（如 store.fetch()）。
  syntax: [
    {
      selector: "MemberExpression[property.name='fetch'][object.name=/^(window|globalThis|self|global)$/]",
      message: FETCH_MESSAGE,
    },
    {
      selector: "MemberExpression[computed=true][property.value='fetch'][object.name=/^(window|globalThis|self|global)$/]",
      message: FETCH_MESSAGE,
    },
    {
      selector: "MemberExpression[computed=true][property.value='fetch'][object.type='TSAsExpression'][object.expression.name=/^(window|globalThis|self|global)$/]",
      message: FETCH_MESSAGE,
    },
    {
      selector: "VariableDeclarator[init.name=/^(window|globalThis|self|global)$/] > ObjectPattern > Property[key.name='fetch']",
      message: FETCH_MESSAGE,
    },
    {
      selector: "VariableDeclarator[init.name=/^(window|globalThis|self|global)$/] > ObjectPattern > Property[key.value='fetch']",
      message: FETCH_MESSAGE,
    },
    {
      selector: "VariableDeclarator[init.type='TSAsExpression'][init.expression.name=/^(window|globalThis|self|global)$/] > ObjectPattern > Property[key.name='fetch']",
      message: FETCH_MESSAGE,
    },
    {
      selector: "VariableDeclarator[init.type='TSAsExpression'][init.expression.name=/^(window|globalThis|self|global)$/] > ObjectPattern > Property[key.value='fetch']",
      message: FETCH_MESSAGE,
    },
    {
      selector: "AssignmentExpression[left.type='ObjectPattern'][right.name=/^(window|globalThis|self|global)$/] > ObjectPattern > Property[key.name='fetch']",
      message: FETCH_MESSAGE,
    },
    {
      selector: "AssignmentExpression[left.type='ObjectPattern'][right.name=/^(window|globalThis|self|global)$/] > ObjectPattern > Property[key.value='fetch']",
      message: FETCH_MESSAGE,
    },
    {
      selector: "AssignmentExpression[left.type='ObjectPattern'][right.type='TSAsExpression'][right.expression.name=/^(window|globalThis|self|global)$/] > ObjectPattern > Property[key.name='fetch']",
      message: FETCH_MESSAGE,
    },
    {
      selector: "AssignmentExpression[left.type='ObjectPattern'][right.type='TSAsExpression'][right.expression.name=/^(window|globalThis|self|global)$/] > ObjectPattern > Property[key.value='fetch']",
      message: FETCH_MESSAGE,
    },
    {
      selector: "CallExpression[callee.type='MemberExpression'][callee.property.name='fetch'][callee.object.name=/^(window|globalThis|self|global)$/]",
      message: FETCH_MESSAGE,
    },
    {
      selector: "MemberExpression[property.name='fetch'] > TSAsExpression[expression.name=/^(window|globalThis|self|global)$/]",
      message: FETCH_MESSAGE,
    },
  ],
}

const LOCAL_STORAGE_BAN = {
  globals: [{ name: 'localStorage', message: LOCAL_STORAGE_MESSAGE }],
  properties: [
    { object: 'window', property: 'localStorage', message: LOCAL_STORAGE_MESSAGE },
    { object: 'globalThis', property: 'localStorage', message: LOCAL_STORAGE_MESSAGE },
  ],
}

/** 按需要禁止的集合生成规则（空集合 = 两个规则都关闭）。 */
function restrictionsFor(...banned) {
  if (banned.length === 0) {
    return {
      'no-restricted-globals': 'off',
      'no-restricted-properties': 'off',
      'no-restricted-syntax': 'off',
    }
  }
  const syntax = banned.flatMap(item => item.syntax ?? [])
  return {
    'no-restricted-globals': ['error', ...banned.flatMap(item => item.globals)],
    'no-restricted-properties': ['error', ...banned.flatMap(item => item.properties)],
    'no-restricted-syntax': syntax.length > 0 ? ['error', ...syntax] : 'off',
  }
}

// ===== 存量遗留豁免名单（精确到文件路径；新增文件一律不得加入）=====
//
// 原则:
// - `src/lib/api/core.ts` 是唯一允许直接调用 fetch 的文件（统一请求底座）；
//   其余 `src/lib/api/*.ts` 子域文件与全仓业务代码一样，只能走 request() / requestRaw() / api.*；
// - `src/lib/storage.ts` 是唯一允许直接访问 localStorage 的文件（集中存储入口）；
// - 下列存量文件尚未迁移，暂按路径逐个豁免（fetch 存量已清零、39 个 localStorage），
//   后续每迁完一个就从名单删除，禁止用通配符放水。

/** 存量直接访问 localStorage 的文件（39 个，含 11 个测试文件；均为历史遗留） */
const LEGACY_LOCAL_STORAGE_FILES = [
  // 运行时代码（28 个）
  'src/components/AdjFactorSyncGate.tsx',
  'src/components/AlertToast.tsx',
  'src/components/Layout.tsx',
  'src/components/SectorRotationCard.tsx',
  'src/components/financials/AiReportBubble.tsx',
  'src/components/stock-analysis/StockAnalysisBubble.tsx',
  // custom/assistant 与 custom/dsa 的历史本地持久化；client.ts 已迁走，下面这些待后续批次收口
  'src/custom/assistant/store.ts',
  'src/custom/assistant/ui/AssistantDrawer.tsx',
  'src/custom/assistant/ui/AssistantFloatingButton.tsx',
  'src/custom/dsa/funnelMetrics.ts',
  'src/lib/backtestTask.ts',
  'src/lib/miningTask.ts',
  'src/lib/monitorBadge.ts',
  'src/lib/notificationSound.ts',
  'src/lib/optimizerTask.ts',
  // React Query 持久化器需要直接拿 window.localStorage 作为 storage 适配器
  'src/lib/queryPersist.ts',
  'src/lib/theme.ts',
  'src/lib/updateCheck.ts',
  'src/lib/useLastStock.ts',
  'src/lib/voiceBroadcast.ts',
  'src/lib/walkforwardTask.ts',
  'src/pages/FundFlow.tsx',
  'src/pages/Paper.tsx',
  'src/pages/Settings.tsx',
  'src/pages/backtest/FactorDiscovery.tsx',
  'src/pages/backtest/MiningWorkbench.tsx',
  'src/pages/settings/MenuSettings.tsx',
  'src/pages/settings/System.tsx',
  // 测试文件（11 个；直接读写 localStorage 夹具）
  'src/components/StockDailyKChart.test.tsx',
  'src/components/screener/DefaultStrategyParamsDialog.test.tsx',
  'src/components/screener/StrategyBuilderDialog.saveCopy.test.tsx',
  'src/custom/dsa/L4Bump.test.tsx',
  'src/custom/dsa/funnelMetrics.test.ts',
  'src/lib/backtestTask.test.ts',
  'src/lib/updateCheck.test.ts',
  'src/pages/FundFlow.test.tsx',
  'src/pages/SectorAnalysis.test.tsx',
  'src/pages/backtest/StrategyBacktest.overlay.test.tsx',
  'src/pages/backtest/StrategyBacktest.stratDelete.test.tsx',
]

const allowFetch = new Set(['src/lib/api/core.ts'])
const allowLocalStorage = new Set(['src/lib/storage.ts', ...LEGACY_LOCAL_STORAGE_FILES])

const baseConfigs = [
  {
    ignores: ['dist/**', 'node_modules/**'],
  },
  {
    ...js.configs.recommended,
    files: ['**/*.{js,mjs,cjs}'],
    languageOptions: {
      ecmaVersion: 2023,
      sourceType: 'module',
      globals: globals.node,
    },
  },
  ...tseslint.configs.recommended,
  {
    files: ['**/*.{ts,tsx}'],
    languageOptions: {
      ecmaVersion: 2023,
      sourceType: 'module',
      globals: { ...globals.browser, ...globals.node },
    },
    plugins: {
      'react-hooks': reactHooks,
    },
    rules: {
      // 启用经典 Hooks 两条规则；v7 插件附带的 React Compiler 规则不适用于当前 React 18 存量代码
      'react-hooks/rules-of-hooks': 'error',
      'react-hooks/exhaustive-deps': 'warn',
      // 存量 API 类型里大量显式 any（历史接口契约）；不在本拍清理范围，避免数百条历史报错
      '@typescript-eslint/no-explicit-any': 'off',
      '@typescript-eslint/no-unused-vars': ['error', {
        argsIgnorePattern: '^_',
        varsIgnorePattern: '^_',
        caughtErrorsIgnorePattern: '^_',
        destructuredArrayIgnorePattern: '^_',
        ignoreRestSiblings: true,
      }],
    },
  },
  {
    files: ['src/**/*.{ts,tsx,js,jsx}'],
    rules: restrictionsFor(FETCH_BAN, LOCAL_STORAGE_BAN),
  },
]

const allowlistConfigs = [
  {
    files: [...allowFetch].filter(file => !allowLocalStorage.has(file)),
    rules: restrictionsFor(LOCAL_STORAGE_BAN),
  },
  {
    files: [...allowLocalStorage].filter(file => !allowFetch.has(file)),
    rules: restrictionsFor(FETCH_BAN),
  },
  {
    files: [...allowFetch].filter(file => allowLocalStorage.has(file)),
    rules: restrictionsFor(),
  },
].filter(entry => entry.files.length > 0)

const config = [
  ...baseConfigs,
  ...allowlistConfigs,
  {
    linterOptions: {
      reportUnusedDisableDirectives: 'error',
    },
  },
]

export default config
