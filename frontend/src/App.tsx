import { Routes, Route, Navigate } from 'react-router-dom'
import { TodayPage } from './pages/TodayPage'
import { InboxPage } from './pages/InboxPage'
import { WallPage } from './pages/WallPage'
import { CombosPage } from './pages/CombosPage'
import { RecommendPage } from './pages/RecommendPage'
import { SettingsPage } from './pages/SettingsPage'
import { SpecPage } from './pages/SpecPage'
import { SpecsListPage } from './pages/SpecsListPage'
import { ProjectsPage } from './pages/ProjectsPage'
import { TasksPage } from './pages/TasksPage'
import { InsightsPage } from './pages/InsightsPage'
import { OrchestratorPage } from './pages/OrchestratorPage'
import { LineagePage } from './pages/LineagePage'
import { CliPage } from './pages/CliPage'
import { FlowPage } from './pages/FlowPage'
import { FilesPage } from './pages/FilesPage'
import { RequirementsDerivedPage } from './pages/RequirementsDerivedPage'

export default function App() {
  return (
    <Routes>
      {/* v4：全部页面统一 V4Shell 工作台壳（各页文件内自带），旧深色 Layout 已退役 */}
      <Route path="/" element={<TodayPage />} />
      <Route path="/inbox" element={<InboxPage />} />
      <Route path="/projects" element={<ProjectsPage />} />
      <Route path="/tasks" element={<TasksPage />} />
      <Route path="/insights" element={<InsightsPage />} />
      <Route path="/orch" element={<OrchestratorPage />} />
      <Route path="/cli" element={<CliPage />} />
      <Route path="/flow" element={<FlowPage />} />
      <Route path="/files" element={<FilesPage />} />
      <Route path="/requirements-derived" element={<RequirementsDerivedPage />} />
      <Route path="/lineage" element={<LineagePage />} />
      <Route path="/wall" element={<WallPage />} />
      <Route path="/compose" element={<Navigate to="/inbox" replace />} />
      <Route path="/combos" element={<CombosPage />} />
      <Route path="/recommend" element={<RecommendPage />} />
      <Route path="/settings" element={<SettingsPage />} />
      <Route path="/specs" element={<SpecsListPage />} />
      <Route path="/specs/:id" element={<SpecPage />} />
      {/* 兜底：未知路径（含已退役的 /legacy）回到今日，避免空白页 */}
      <Route path="*" element={<Navigate to="/" replace />} />
    </Routes>
  )
}
