import { useEffect, useState, type ReactNode } from "react"

import SplashScreen from "./components/SplashScreen"
import Dashboard from "./components/Dashboard"
import ChatScreen from "./components/ChatScreen"
import SettingsScreen from "./components/SettingsScreen"
import FilesScreen from "./components/FilesScreen"
import TasksScreen from "./components/TasksScreen"
import IntroVideo from "./components/IntroVideo"

type Page =
  | "splash"
  | "dashboard"
  | "chat"
  | "settings"
  | "files"
  | "tasks"

function App() {
  const [showIntroVideo, setShowIntroVideo] = useState(true)
  const [page, setPage] = useState<Page>("splash")

  const withThemeControls = (content: ReactNode) => content

  useEffect(() => {
    if (showIntroVideo || page !== "splash") return

    const timer = setTimeout(() => {
      setPage("dashboard")
    }, 2000)

    return () => clearTimeout(timer)
  }, [page, showIntroVideo])

  if (showIntroVideo) {
    return (
      <IntroVideo
        onComplete={() => {
          setShowIntroVideo(false)
        }}
      />
    )
  }

  if (page === "splash") {
    return withThemeControls(<SplashScreen />)
  }

  if (page === "dashboard") {
    return withThemeControls(
      <Dashboard
        onOpenChat={() => setPage("chat")}
        onOpenSettings={() => setPage("settings")}
        onOpenFiles={() => setPage("files")}
        onOpenTasks={() => setPage("tasks")}
      />
    )
  }

  if (page === "chat") {
    return withThemeControls(
      <ChatScreen
        onBackToDashboard={() => setPage("dashboard")}
        onOpenSettings={() => setPage("settings")}
        onOpenFiles={() => setPage("files")}
        onOpenTasks={() => setPage("tasks")}
      />
    )
  }

  if (page === "files") {
    return withThemeControls(
      <FilesScreen
        onBackToDashboard={() => setPage("dashboard")}
        onOpenChat={() => setPage("chat")}
        onOpenTasks={() => setPage("tasks")}
        onOpenSettings={() => setPage("settings")}
      />
    )
  }

  if (page === "tasks") {
    return withThemeControls(
      <TasksScreen
        onBackToDashboard={() => setPage("dashboard")}
        onOpenChat={() => setPage("chat")}
        onOpenFiles={() => setPage("files")}
        onOpenSettings={() => setPage("settings")}
      />
    )
  }

  if (page === "settings") {
    return withThemeControls(
      <SettingsScreen
        onBackToDashboard={() => setPage("dashboard")}
        onOpenChat={() => setPage("chat")}
        onOpenFiles={() => setPage("files")}
        onOpenTasks={() => setPage("tasks")}
      />
    )
  }

  return null
}

export default App