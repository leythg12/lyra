import { lazy, type ReactNode } from "react";
import { Route, Routes } from "react-router-dom";
import { AuthProvider, RedirectIfAuthed, RequireAuth } from "@/auth/AuthContext";
import { ToastProvider } from "@/components/ui";
import { AppShell } from "@/components/layout/AppShell";
import { PreviewProvider } from "@/components/layout/PreviewPlayer";
import { LoginPage, SignupPage } from "@/pages/AuthPages";
import { DashboardPage } from "@/pages/DashboardPage";
import { NotFoundPage } from "@/pages/NotFoundPage";

// Route-level code splitting. Upload pulls in music-metadata + hash-wasm; playlist detail pulls dnd-kit.
const LibraryPage = lazy(() => import("@/pages/LibraryPage"));
const DuplicatesPage = lazy(() => import("@/pages/DuplicatesPage"));
const UploadPage = lazy(() => import("@/pages/UploadPage"));
const PlaylistsPage = lazy(() => import("@/pages/PlaylistsPage"));
const PlaylistDetailPage = lazy(() => import("@/pages/PlaylistDetailPage"));
const DevicesPage = lazy(() => import("@/pages/DevicesPage"));
const ClaimDevicePage = lazy(() => import("@/pages/ClaimDevicePage"));
const DeviceDetailPage = lazy(() => import("@/pages/DeviceDetailPage"));
const SettingsPage = lazy(() => import("@/pages/SettingsPage"));

export function Providers({ children }: { children: ReactNode }) {
  return (
    <ToastProvider>
      <AuthProvider>
        <PreviewProvider>{children}</PreviewProvider>
      </AuthProvider>
    </ToastProvider>
  );
}

export function AppRoutes() {
  return (
    <Routes>
      <Route path="/login" element={<RedirectIfAuthed><LoginPage /></RedirectIfAuthed>} />
      <Route path="/signup" element={<RedirectIfAuthed><SignupPage /></RedirectIfAuthed>} />
      <Route element={<RequireAuth><AppShell /></RequireAuth>}>
        <Route index element={<DashboardPage />} />
        <Route path="library" element={<LibraryPage />} />
        <Route path="library/duplicates" element={<DuplicatesPage />} />
        <Route path="upload" element={<UploadPage />} />
        <Route path="playlists" element={<PlaylistsPage />} />
        <Route path="playlists/:id" element={<PlaylistDetailPage />} />
        <Route path="devices" element={<DevicesPage />} />
        <Route path="devices/claim" element={<ClaimDevicePage />} />
        <Route path="devices/:id" element={<DeviceDetailPage />} />
        <Route path="settings" element={<SettingsPage />} />
        <Route path="*" element={<NotFoundPage />} />
      </Route>
    </Routes>
  );
}

export default function App() {
  return (
    <Providers>
      <AppRoutes />
    </Providers>
  );
}
