"use strict";
// Minimal stand-in for the "electron" module: enough for Foundry's ElectronWindow wrapper.
const { EventEmitter } = require("events");

const app = new EventEmitter();
app.isReady = () => false;                 // never "ready": the wrapper then waits forever and opens no window
app.commandLine = { appendSwitch() {} };
app.setUserTasks = () => {};
app.getPath = () => require("os").tmpdir();
app.quit = () => process.exit(0);

class BrowserWindow extends EventEmitter {
  constructor(options) {
    super();
    this.options = options;
    this.webContents = { setWindowOpenHandler() {} };
  }
  setFullScreen() {}
  maximize() {}
  setMenuBarVisibility() {}
}

module.exports = {
  app,
  BrowserWindow,
  Menu: { buildFromTemplate: () => ({}), setApplicationMenu() {} },
  shell: { openExternal() {}, showItemInFolder() {} },
  systemPreferences: { askForMediaAccess() {} }
};
