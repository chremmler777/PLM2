/**
 * App - Main application component with routing
 */

import { useEffect } from 'react';
import { BrowserRouter, Routes, Route, Navigate } from 'react-router-dom';
import { OpenChangeBridge } from './components/changes/plan/openChange';
import { QueryClientProvider, QueryClient } from '@tanstack/react-query';
import { Toaster } from 'sonner';
import { AuthProvider, useAuth } from './contexts/AuthContext';
import { ThemeProvider } from './contexts/ThemeContext';
import ProjectsPage from './pages/ProjectsPage';
import ProjectDetailPage from './pages/ProjectDetailPage';
import ProjectDetailPopout from './pages/ProjectDetailPopout';
import PartDetail from './pages/PartDetail';
import DfmPopout from './pages/DfmPopout';
import PlanPopout from './pages/PlanPopout';
import WorkflowDesignerPage from './pages/WorkflowDesignerPage';
import MyTasksPage from './pages/MyTasksPage';
import CatalogPage from './pages/CatalogPage';
import PaintsPage from './pages/PaintsPage';
import Dashboard from './pages/Dashboard';
import SuppliersPage from './pages/SuppliersPage';
import LessonsLearnedPage from './pages/LessonsLearnedPage';
import LessonsKpiBoardPage from './pages/LessonsKpiBoardPage';
import ChangesPage from './pages/ChangesPage';
import ChangeDetailPage from './pages/ChangeDetailPage';
import ReportsPage from './pages/ReportsPage';
import EcrKpiBoardPage from './pages/EcrKpiBoardPage';
import LopOverviewPage from './pages/LopOverviewPage';
import ProjectLopPage from './pages/ProjectLopPage';
import ProjectToolStatusPage from './pages/ProjectToolStatusPage';
import PnlPage from './pages/PnlPage';
import CostSheetPage from './pages/CostSheetPage';
import ProcessMapPage from './pages/ProcessMapPage';
import TrainingPage from './pages/TrainingPage';
import TrainingRunPage from './pages/TrainingRunPage';
import TrainingHandoutPage from './pages/TrainingHandoutPage';
import DepartmentsAdminPage from './pages/DepartmentsAdminPage';
import AppLayout from './components/layout/AppLayout';
import SandboxBanner, { IS_SANDBOX_INSTANCE } from './sandboxInstance/SandboxBanner';

// Defaults against refetch storms (a change page made 32 to 72 calls on load):
// data counts as fresh for 30 s, a tab switch does not refetch everything,
// one retry. Mutations still invalidate what they touch; pages that need a
// live view keep their own refetchInterval / refetchOnWindowFocus.
const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 30_000,
      refetchOnWindowFocus: false,
      retry: 1,
    },
  },
});
// Reference data that only changes with an admin edit: fetch once per session.
queryClient.setQueryDefaults(['workflow', 'departments'], { staleTime: Infinity });
queryClient.setQueryDefaults(['plants'], { staleTime: Infinity });

function ProtectedRoute({ children, bare = false }: { children: React.ReactNode; bare?: boolean }) {
  const { isAuthenticated, loading } = useAuth();
  if (loading) return null; // or a spinner
  if (!isAuthenticated) {
    window.location.href = '/';
    return null;
  }
  return bare ? <>{children}</> : <AppLayout>{children}</AppLayout>;
}

function AppRoutes() {
  return (
    <Routes>
      <Route
        path="/dashboard"
        element={
          <ProtectedRoute>
            <Dashboard />
          </ProtectedRoute>
        }
      />
      <Route
        path="/projects"
        element={
          <ProtectedRoute>
            <ProjectsPage />
          </ProtectedRoute>
        }
      />
      <Route
        path="/projects/:projectId"
        element={
          <ProtectedRoute>
            <ProjectDetailPage />
          </ProtectedRoute>
        }
      />
      {/* The project's LOP on its own page (minutes mail and notifications link here). */}
      <Route
        path="/projects/:projectId/lop"
        element={
          <ProtectedRoute>
            <ProjectLopPage />
          </ProtectedRoute>
        }
      />
      {/* The project's tool status (Werkzeugstatus, German by default) for readers outside engineering. */}
      <Route
        path="/projects/:projectId/lop/tool-status"
        element={
          <ProtectedRoute>
            <ProjectToolStatusPage />
          </ProtectedRoute>
        }
      />
      {/* Pop-out detail window: the detail pane alone, no sidebar. */}
      <Route
        path="/projects/:projectId/detail"
        element={
          <ProtectedRoute bare>
            <ProjectDetailPopout />
          </ProtectedRoute>
        }
      />
      <Route
        path="/parts/:partId"
        element={
          <ProtectedRoute>
            <PartDetail />
          </ProtectedRoute>
        }
      />
      {/* Pop-out DFM window: a tool's DFM archive alone, no sidebar. */}
      <Route
        path="/parts/:partId/dfm"
        element={
          <ProtectedRoute bare>
            <DfmPopout />
          </ProtectedRoute>
        }
      />
      {/* Pop-out general tooling DFM window: a project's DFM topics for all its tools. */}
      <Route
        path="/projects/:projectId/dfm"
        element={
          <ProtectedRoute bare>
            <DfmPopout />
          </ProtectedRoute>
        }
      />
      {/* Pop-out plan window: one change plan (quote or detailed) alone, no sidebar. */}
      <Route
        path="/changes/:changeId/plan/:plan"
        element={
          <ProtectedRoute bare>
            <PlanPopout />
          </ProtectedRoute>
        }
      />
      <Route
        path="/workflows"
        element={
          <ProtectedRoute>
            <WorkflowDesignerPage />
          </ProtectedRoute>
        }
      />
      {/* Admin only (the page says so to anyone else; the API answers 403). */}
      <Route
        path="/admin/departments"
        element={
          <ProtectedRoute>
            <DepartmentsAdminPage />
          </ProtectedRoute>
        }
      />
      <Route
        path="/my-tasks"
        element={
          <ProtectedRoute>
            <MyTasksPage />
          </ProtectedRoute>
        }
      />
      <Route
        path="/catalog"
        element={
          <ProtectedRoute>
            <CatalogPage />
          </ProtectedRoute>
        }
      />
      <Route
        path="/paints"
        element={
          <ProtectedRoute>
            <PaintsPage />
          </ProtectedRoute>
        }
      />
      <Route
        path="/suppliers"
        element={
          <ProtectedRoute>
            <SuppliersPage />
          </ProtectedRoute>
        }
      />
      <Route
        path="/lessons"
        element={
          <ProtectedRoute>
            <LessonsLearnedPage />
          </ProtectedRoute>
        }
      />
      <Route
        path="/lessons/kpis"
        element={
          <ProtectedRoute>
            <LessonsKpiBoardPage />
          </ProtectedRoute>
        }
      />
      <Route
        path="/changes/kpis"
        element={
          <ProtectedRoute>
            <EcrKpiBoardPage />
          </ProtectedRoute>
        }
      />
      <Route
        path="/changes"
        element={
          <ProtectedRoute>
            <ChangesPage />
          </ProtectedRoute>
        }
      />
      <Route
        path="/changes/:id"
        element={
          <ProtectedRoute>
            <ChangeDetailPage />
          </ProtectedRoute>
        }
      />
      <Route
        path="/reports"
        element={
          <ProtectedRoute>
            <ReportsPage />
          </ProtectedRoute>
        }
      />
      {/* Project LOPs across all projects: control KPIs, by project and department. */}
      <Route
        path="/lop"
        element={
          <ProtectedRoute>
            <LopOverviewPage />
          </ProtectedRoute>
        }
      />
      <Route
        path="/pnl"
        element={
          <ProtectedRoute>
            <PnlPage />
          </ProtectedRoute>
        }
      />
      {/* The ECR process map — the team's shared picture of the flow. */}
      <Route
        path="/process-map"
        element={
          <ProtectedRoute>
            <ProcessMapPage />
          </ProtectedRoute>
        }
      />
      <Route
        path="/cost-sheet"
        element={
          <ProtectedRoute>
            <CostSheetPage />
          </ProtectedRoute>
        }
      />
      {/* ECR training: the record and the manual in the layout; the practical
          check and the printable handout bare. The check must run outside the
          layout: its sandbox takes over the shared API client, and the
          sidebar's live polling must not share the page with it. */}
      <Route
        path="/training"
        element={
          <ProtectedRoute>
            <TrainingPage />
          </ProtectedRoute>
        }
      />
      <Route
        path="/training/run/:role"
        element={
          <ProtectedRoute bare>
            <TrainingRunPage />
          </ProtectedRoute>
        }
      />
      <Route
        path="/training/handout/:role"
        element={
          <ProtectedRoute bare>
            <TrainingHandoutPage />
          </ProtectedRoute>
        }
      />
      <Route path="/" element={<Navigate to="/dashboard" />} />
    </Routes>
  );
}

export default function App() {
  // A file dropped anywhere outside an explicit drop zone would otherwise make
  // the browser navigate to open the file, blanking the SPA. Swallow stray
  // file-drops at the window level. Real drop zones still receive and handle
  // their own drop event; this only cancels the browser's default navigation.
  useEffect(() => {
    const swallow = (e: DragEvent) => {
      if (e.dataTransfer?.types?.includes('Files')) e.preventDefault();
    };
    window.addEventListener('dragover', swallow);
    window.addEventListener('drop', swallow);
    return () => {
      window.removeEventListener('dragover', swallow);
      window.removeEventListener('drop', swallow);
    };
  }, []);

  return (
    <QueryClientProvider client={queryClient}>
      <ThemeProvider>
        <AuthProvider>
          <BrowserRouter basename={import.meta.env.BASE_URL.replace(/\/$/, '')}>
            {IS_SANDBOX_INSTANCE && <SandboxBanner />}
            <AppRoutes />
            <OpenChangeBridge />
            <Toaster position="bottom-right" theme="dark" richColors closeButton />
          </BrowserRouter>
        </AuthProvider>
      </ThemeProvider>
    </QueryClientProvider>
  );
}
