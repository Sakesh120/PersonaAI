const { app, BrowserWindow, ipcMain, dialog, shell } = require("electron")
const { randomUUID } = require("node:crypto")
const path = require("path")
const fs = require("fs")

const FILES_DIR = path.join(app.getPath("userData"), "PersonaAI-Files")
const FILES_DB = path.join(FILES_DIR, "files.json")
const API_BASE_URL = (process.env.PERSONA_API_URL || process.env.VITE_API_URL || "http://127.0.0.1:3001").replace(/\/$/, "")

function mimeTypeForPath(filePath) {
  const types = {
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".csv": "text/csv",
    ".json": "application/json",
    ".xml": "application/xml",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
    ".toml": "application/toml",
    ".ts": "text/typescript",
    ".tsx": "text/typescript",
    ".js": "text/javascript",
    ".jsx": "text/javascript",
    ".py": "text/x-python",
    ".sql": "application/sql",
    ".css": "text/css",
    ".html": "text/html",
    ".log": "text/plain",
    ".rst": "text/plain",
  }
  return types[path.extname(filePath).toLowerCase()] || "application/octet-stream"
}

async function indexDocument(filePath, originalName, mimeType, conversationId) {
  const formData = new FormData()
  const contents = fs.readFileSync(filePath)
  formData.append("file", new Blob([contents], { type: mimeType }), originalName)
  if (conversationId) {
    formData.append("conversationId", conversationId)
  }

  const response = await fetch(`${API_BASE_URL}/api/documents/upload`, {
    method: "POST",
    body: formData,
  })

  if (!response.ok) {
    const responseText = await response.text()
    let message = responseText
    try {
      const body = JSON.parse(responseText)
      message = body.error || body.details || responseText
    } catch {
      message = responseText
    }
    throw new Error(message || `Upload failed (${response.status})`)
  }
  return response.json()
}

function ensureStorage() {
  if (!fs.existsSync(FILES_DIR)) {
    fs.mkdirSync(FILES_DIR, { recursive: true })
  }

  if (!fs.existsSync(FILES_DB)) {
    fs.writeFileSync(FILES_DB, "[]", "utf8")
  }
}

function readFiles() {
  ensureStorage()
  const files = JSON.parse(fs.readFileSync(FILES_DB, "utf8"))
  if (!Array.isArray(files)) {
    throw new Error("Saved file data must be an array")
  }
  return files
}

function saveFileList(files) {
  ensureStorage()
  fs.writeFileSync(FILES_DB, JSON.stringify(files, null, 2), "utf8")
}

function createWindow() {
  const win = new BrowserWindow({
    width: 1440,
    height: 900,
    minWidth: 1100,
    minHeight: 700,

    webPreferences: {
      preload: path.join(__dirname, "preload.cjs"),
      contextIsolation: true,
      nodeIntegration: false,
    },
  })

  win.loadURL("http://localhost:5173")
}

/* ================================
   FILE STORAGE
================================ */

// Get saved files
ipcMain.handle("files:get", () => {
  return readFiles()
})

// Select and save files
ipcMain.handle("files:select", async (_event, conversationId) => {
  ensureStorage()

  const result = await dialog.showOpenDialog({
    properties: ["openFile", "multiSelections"],
  })

  if (result.canceled) {
    return []
  }

  const currentFiles = readFiles()
  const newFiles = []

  for (const sourcePath of result.filePaths) {
    const originalName = path.basename(sourcePath)
    const mimeType = mimeTypeForPath(sourcePath)
    const fileInfo = {
      id: randomUUID(),
      name: originalName,
      storedName: "",
      size: 0,
      type: mimeType,
      path: "",
      uploadedAt: new Date().toISOString(),
      indexed: false,
    }

    try {
      const safeName = `${Date.now()}-${Math.random()
        .toString(36)
        .slice(2, 8)}-${originalName}`

      const destinationPath = path.join(FILES_DIR, safeName)
      fs.copyFileSync(sourcePath, destinationPath)
      const stats = fs.statSync(destinationPath)
      fileInfo.storedName = safeName
      fileInfo.size = stats.size
      fileInfo.path = destinationPath

      try {
        const document = await indexDocument(destinationPath, originalName, mimeType, conversationId)
        fileInfo.id = document.id
        fileInfo.name = document.name
        fileInfo.size = document.size
        fileInfo.type = document.mimeType
        fileInfo.uploadedAt = document.createdAt
        fileInfo.indexed = true
      } catch (error) {
        fileInfo.indexingError = error.message || "Document indexing failed"
        try {
          fs.unlinkSync(destinationPath)
          fileInfo.storedName = ""
          fileInfo.path = ""
        } catch (cleanupError) {
          console.error("Could not remove a local copy after document upload failed:", cleanupError)
        }
      }
    } catch (error) {
      fileInfo.indexingError = error.message || "Could not save the selected file"
    }

    if (fileInfo.indexed) {
      currentFiles.push(fileInfo)
    }
    newFiles.push(fileInfo)
  }

  saveFileList(currentFiles)

  return newFiles
})

// Delete saved file
ipcMain.handle("files:delete", async (_event, id) => {
  if (typeof id !== "string" || !id.trim()) {
    throw new Error("A document ID is required")
  }
  const files = readFiles()
  const fileToDelete = files.find((file) => file.id === id)
  let storedPath
  if (fileToDelete?.path) {
    const managedDirectory = path.resolve(FILES_DIR)
    storedPath = path.resolve(fileToDelete.path)
    if (path.dirname(storedPath) !== managedDirectory) {
      throw new Error("Saved file path is outside managed storage")
    }
  }

  if (!fileToDelete || fileToDelete.indexed) {
    const response = await fetch(`${API_BASE_URL}/api/documents/${encodeURIComponent(id)}`, {
      method: "DELETE",
    })
    if (!response.ok) {
      const responseText = await response.text()
      let message = responseText
      try {
        const body = JSON.parse(responseText)
        message = body.error || body.details || responseText
      } catch {
        message = responseText
      }
      throw new Error(message || `Document deletion failed (${response.status})`)
    }
  }

  const updatedFiles = files.filter((file) => file.id !== id)
  if (fileToDelete && !fileToDelete.indexed) {
    saveFileList(updatedFiles)
    if (storedPath && fs.existsSync(storedPath)) {
      fs.unlinkSync(storedPath)
    }
    return true
  }

  try {
    saveFileList(updatedFiles)
  } catch (error) {
    console.error("Document was deleted but its local file list could not be updated:", error)
  }
  if (storedPath && fs.existsSync(storedPath)) {
    try {
      fs.unlinkSync(storedPath)
    } catch (error) {
      console.error("Document was deleted but its local file could not be removed:", error)
    }
  }
  return true
})

// Open saved file
ipcMain.handle("files:open", async (_event, id) => {
  const files = readFiles()

  const file = files.find((item) => item.id === id)

  if (!file || !fs.existsSync(file.path)) {
    return false
  }

  await shell.openPath(file.path)

  return true
})

/* ================================
   ELECTRON APP
================================ */

app.whenReady().then(() => {
  ensureStorage()

  createWindow()

  app.on("activate", () => {
    if (BrowserWindow.getAllWindows().length === 0) {
      createWindow()
    }
  })
})

app.on("window-all-closed", () => {
  if (process.platform !== "darwin") {
    app.quit()
  }
})