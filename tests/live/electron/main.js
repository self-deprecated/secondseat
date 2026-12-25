const { app, BrowserWindow } = require('electron');
const page = process.argv.find(a => a.endsWith('.html')) ?? '../chat.html';
app.whenReady().then(() => new BrowserWindow({ width: 760, height: 620, title: 'Team chat' }).loadFile(page));
