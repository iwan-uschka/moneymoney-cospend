// The setup window: one NSWindow whose content Python replaces step by step.
// Run as `osascript -l JavaScript wizard.js [--check]`. Protocol (one JSON object
// per line; see AGENTS.md):
//   stdin  (commands): {"cmd":"show", ...screen}, {"cmd":"status","text":...}, {"cmd":"quit"},
//                      {"cmd":"click","id":...,"value":...},
//                      {"cmd":"mouse","id":...,"value":...},
//                      {"cmd":"key","key":"return"|"escape"} (the last three only with --check)
//   stdout (events):   {"event":"ready"}, {"event":"shown"},
//                      {"event":"button","id":...,"value":...},
//                      {"event":"error","message":...}, {"event":"closed"}, {"event":"bye"}
// --check builds and renders everything in a fully transparent window that never
// takes focus, so tests can drive the real Cocoa code without anything appearing.
// "click" presses a button directly, and answers with an error event when the screen
// already answered or has no buttons. "mouse" and "key" post real mouse and key
// events that go through the event loop below, the same way a user's click does;
// "mouse" with id "@close" clicks the window's close button.
ObjC.import('Cocoa');

var W = 540, H = 400;
// NSEventMaskAny is NSUIntegerMax. The JXA bridge returns $.NSEventMaskAny as the
// string "9223372036854775807", which arrives as a mask that matches no event:
// the window then never receives a click or a key press. -1 is all bits set.
var ANY_EVENT = -1;
var STYLE = 1 | 2;  // NSWindowStyleMaskTitled | NSWindowStyleMaskClosable
var CLOSE_ID = '@close';
var KEYS = { 'return': ['\r', 36], 'escape': ['\u001b', 53] };
var state = {
  done: false, check: false, waiting: false, window: null, target: null, stdin: null,
  buffer: null, ids: [], buttons: [], input: null, kind: 'none', busyLabel: null
};

function emit(obj) {
  var line = JSON.stringify(obj) + '\n';
  $.NSFileHandle.fileHandleWithStandardOutput.writeData($(line).dataUsingEncoding($.NSUTF8StringEncoding));
}

ObjC.registerSubclass({
  name: 'MMCWizardTarget',
  methods: {
    'clicked:': { types: ['void', ['id']], implementation: function (sender) { clicked(sender.tag); } },
    'dataReady:': { types: ['void', ['id']], implementation: function (note) { dataReady(note); } },
    // The close button: counts as Cancel and ends the window process.
    'windowShouldClose:': { types: ['bool', ['id']], implementation: function (_sender) { closeWindow(); return false; } }
  }
});

function dataReady(note) {
  var data = note.userInfo.objectForKey($.NSFileHandleNotificationDataItem);
  if (data.isNil() || data.length == 0) { state.done = true; return; }  // Python closed stdin
  state.buffer.appendData(data);
  var text = $.NSString.alloc.initWithDataEncoding(state.buffer, $.NSUTF8StringEncoding);
  if (!text.isNil()) {  // nil: a UTF-8 sequence is cut in half, wait for the rest
    var s = ObjC.unwrap(text);
    var end = s.lastIndexOf('\n');
    if (end >= 0) {
      state.buffer = $.NSMutableData.dataWithData($(s.slice(end + 1)).dataUsingEncoding($.NSUTF8StringEncoding));
      s.slice(0, end).split('\n').forEach(function (line) { if (line) { handle(line); } });
    }
  }
  if (!state.done) { state.stdin.readInBackgroundAndNotify; }
}

function handle(line) {
  var msg;
  try { msg = JSON.parse(line); } catch (e) { emit({ event: 'error', message: 'unreadable command' }); return; }
  try {
    if (msg.cmd === 'show') { render(msg); emit({ event: 'shown' }); }
    else if (msg.cmd === 'status') { setStatus(msg.text); emit({ event: 'shown' }); }
    else if (msg.cmd === 'quit') { state.done = true; }
    else if (msg.cmd === 'click' && state.check) { clickById(msg.id, msg.value); }
    else if (msg.cmd === 'mouse' && state.check) { postMouse(msg.id, msg.value); }
    else if (msg.cmd === 'key' && state.check && KEYS[msg.key]) { postKey(msg.key); }
    else { emit({ event: 'error', message: 'unknown command' }); }
  } catch (e) {
    emit({ event: 'error', message: String(e).slice(0, 300) });
  }
}

function label(text, x, y, w, h, wrap) {
  var field = wrap ? $.NSTextField.wrappingLabelWithString($(text)) : $.NSTextField.labelWithString($(text));
  field.frame = $.NSMakeRect(x, y, w, h);
  state.window.contentView.addSubview(field);
  return field;
}

function render(msg) {
  var content = state.window.contentView;
  content.setSubviews($.NSArray.array);
  state.ids = []; state.buttons = []; state.input = null; state.kind = msg.input || 'none'; state.busyLabel = null;

  // Step 0 (the update screens) has a title but no step number.
  var title = msg.step > 0 ? 'Step ' + msg.step + ' of ' + msg.total + ': ' + msg.title : msg.title;
  var head = label(title, 20, H - 46, W - 40, 24, false);
  head.font = $.NSFont.boldSystemFontOfSize(15);
  label(msg.text || '', 20, 222, W - 40, H - 46 - 8 - 222, true);

  if (state.kind === 'area') {
    var scroll = $.NSScrollView.alloc.initWithFrame($.NSMakeRect(20, 132, W - 40, 84));
    scroll.hasVerticalScroller = true;
    scroll.borderType = $.NSBezelBorder;
    var size = scroll.contentSize;
    var tv = $.NSTextView.alloc.initWithFrame($.NSMakeRect(0, 0, size.width, size.height));
    tv.minSize = $.NSMakeSize(0, size.height);
    tv.maxSize = $.NSMakeSize(1e7, 1e7);
    tv.verticallyResizable = true;
    tv.horizontallyResizable = false;  // long links wrap
    tv.autoresizingMask = $.NSViewWidthSizable;
    tv.textContainer.containerSize = $.NSMakeSize(size.width, 1e7);
    tv.textContainer.widthTracksTextView = true;
    tv.richText = false;
    tv.automaticQuoteSubstitutionEnabled = false;
    tv.automaticDashSubstitutionEnabled = false;
    tv.automaticTextReplacementEnabled = false;
    tv.automaticLinkDetectionEnabled = false;
    tv.font = $.NSFont.userFixedPitchFontOfSize(12);
    tv.string = $(msg.value || '');
    scroll.documentView = tv;
    content.addSubview(scroll);
    state.input = tv;
  } else if (state.kind === 'secure') {
    var sf = $.NSSecureTextField.alloc.initWithFrame($.NSMakeRect(20, 186, W - 40, 24));
    content.addSubview(sf);
    state.input = sf;
  } else if (state.kind === 'popup') {
    var pop = $.NSPopUpButton.alloc.initWithFramePullsDown($.NSMakeRect(20, 184, W - 40, 26), false);
    (msg.items || []).forEach(function (item) { pop.addItemWithTitle($(item)); });
    if (msg.value) { pop.selectItemWithTitle($(msg.value)); }
    content.addSubview(pop);
    state.input = pop;
  }

  if (msg.busy) {
    var spin = $.NSProgressIndicator.alloc.initWithFrame($.NSMakeRect(20, 104, 16, 16));
    spin.style = $.NSProgressIndicatorStyleSpinning;
    spin.controlSize = $.NSControlSizeSmall;
    spin.displayedWhenStopped = false;
    content.addSubview(spin);
    spin.startAnimation(null);
    state.busyLabel = label(msg.busy, 44, 102, W - 64, 20, false);
  }
  if (msg.error) {
    var err = label(msg.error, 20, 58, W - 40, 40, true);
    err.textColor = $.NSColor.systemRedColor;
    if (msg.busy === '' && !state.input) { err.frame = $.NSMakeRect(20, 58, W - 40, 150); }
  }

  var x = W - 20, buttons = msg.buttons || [];
  for (var i = buttons.length - 1; i >= 0; i--) {
    var b = addButton(buttons[i].id, buttons[i].label);
    var bw = Math.max(96, buttons[i].label.length * 8 + 32);
    x -= bw;
    b.frame = $.NSMakeRect(x, 14, bw, 32);
    x -= 8;
    if (i === buttons.length - 1) { b.keyEquivalent = $('\r'); }
  }
  if (msg.cancel) {
    var c = addButton('cancel', 'Cancel');
    c.frame = $.NSMakeRect(20, 14, 96, 32);
    c.keyEquivalent = $('\u001b');
  }
  state.waiting = state.ids.length > 0;
  if (state.input) { state.window.makeFirstResponder(state.input); }
}

function setStatus(text) {
  // Replaces the busy screen's status line (download progress) without redrawing the screen.
  if (typeof text !== 'string') { throw new Error('status needs a text'); }
  if (state.busyLabel) { state.busyLabel.stringValue = $(text); }
}

function addButton(id, title) {
  var b = $.NSButton.buttonWithTitleTargetAction($(title), state.target, 'clicked:');
  b.tag = state.ids.length;
  state.ids.push(id);
  state.buttons.push(b);
  state.window.contentView.addSubview(b);
  return b;
}

function currentValue() {
  if (!state.input) { return ''; }
  if (state.kind === 'area') { return ObjC.unwrap(state.input.string) || ''; }
  if (state.kind === 'secure') { return ObjC.unwrap(state.input.stringValue) || ''; }
  if (state.kind === 'popup') { var t = state.input.titleOfSelectedItem; return t.isNil() ? '' : ObjC.unwrap(t); }
  return '';
}

function clicked(tag) {
  var id = state.ids[tag];
  if (id === undefined || !state.waiting) { return; }
  state.waiting = false;  // one answer per screen; the next "show" enables buttons again
  state.buttons.forEach(function (b) { b.enabled = false; });
  emit({ event: 'button', id: id, value: id === 'cancel' ? '' : currentValue() });
}

function closeWindow() {
  if (state.done) { return; }
  emit({ event: 'closed' });
  state.done = true;
}

function setValue(value) {
  if (typeof value !== 'string' || !state.input) { return; }
  if (state.kind === 'area') { state.input.string = $(value); }
  else if (state.kind === 'secure') { state.input.stringValue = $(value); }
  else if (state.kind === 'popup') { state.input.selectItemWithTitle($(value)); }
}

function clickById(id, value) {
  var tag = state.ids.indexOf(id);
  if (tag < 0) { emit({ event: 'error', message: 'no such button' }); return; }
  if (!state.waiting) { emit({ event: 'error', message: 'screen is not waiting for an answer' }); return; }
  setValue(value);
  state.buttons[tag].performClick(null);
}

function postMouse(id, value) {
  var view = id === CLOSE_ID ? state.window.standardWindowButton($.NSWindowCloseButton) : state.buttons[state.ids.indexOf(id)];
  if (view === undefined || view.isNil()) { emit({ event: 'error', message: 'no such button' }); return; }
  setValue(value);
  var size = view.bounds.size;  // the view's centre in window coordinates
  var at = view.convertPointToView($.NSMakePoint(size.width / 2, size.height / 2), $());
  var app = $.NSApplication.sharedApplication;
  [[$.NSEventTypeLeftMouseDown, 1], [$.NSEventTypeLeftMouseUp, 0]].forEach(function (e) {
    app.postEventAtStart($.NSEvent.mouseEventWithTypeLocationModifierFlagsTimestampWindowNumberContextEventNumberClickCountPressure(
      e[0], at, 0, 0, state.window.windowNumber, null, 0, 1, e[1]), false);
  });
}

function postKey(name) {
  var key = KEYS[name], app = $.NSApplication.sharedApplication;
  [$.NSEventTypeKeyDown, $.NSEventTypeKeyUp].forEach(function (type) {
    app.postEventAtStart($.NSEvent.keyEventWithTypeLocationModifierFlagsTimestampWindowNumberContextCharactersCharactersIgnoringModifiersIsARepeatKeyCode(
      type, $.NSMakePoint(0, 0), 0, 0, state.window.windowNumber, null, $(key[0]), $(key[0]), false, key[1]), false);
  });
}

function editMenu(app) {
  // Without an Edit menu, Cmd-V/C/X/A do nothing in text fields of an app without a menu bar.
  var bar = $.NSMenu.alloc.init;
  var appItem = $.NSMenuItem.alloc.init;
  bar.addItem(appItem);
  var editItem = $.NSMenuItem.alloc.init;
  bar.addItem(editItem);
  var edit = $.NSMenu.alloc.initWithTitle($('Edit'));
  [['Undo', 'undo:', 'z'], ['Cut', 'cut:', 'x'], ['Copy', 'copy:', 'c'], ['Paste', 'paste:', 'v'],
   ['Select All', 'selectAll:', 'a']].forEach(function (e) {
    edit.addItemWithTitleActionKeyEquivalent($(e[0]), e[1], $(e[2]));
  });
  editItem.submenu = edit;
  app.mainMenu = bar;
}

function nextEvent(app, seconds) {
  var ev = app.nextEventMatchingMaskUntilDateInModeDequeue(
    ANY_EVENT, $.NSDate.dateWithTimeIntervalSinceNow(seconds), $.NSDefaultRunLoopMode, true);
  return ev.isNil() ? null : ev;
}

function waitUntilOnScreen(app) {
  // Mouse events posted before the window server reports the window (an AppKit-defined event
  // for it) land at the wrong place. Wait for that event, at most 3 seconds.
  var deadline = Date.now() + 3000;
  while (Date.now() < deadline) {
    var ev = nextEvent(app, 0.05);
    if (!ev) { continue; }
    var mine = ev.type == $.NSEventTypeAppKitDefined && ev.windowNumber == state.window.windowNumber;
    app.sendEvent(ev);
    if (mine) { return; }
  }
}

function run(argv) {
  state.check = argv.length > 0 && argv[0] === '--check';
  var app = $.NSApplication.sharedApplication;
  app.setActivationPolicy($.NSApplicationActivationPolicyAccessory);  // no Dock icon
  app.finishLaunching;
  editMenu(app);
  state.window = $.NSWindow.alloc.initWithContentRectStyleMaskBackingDefer(
    $.NSMakeRect(0, 0, W, H), STYLE, $.NSBackingStoreBuffered, false);
  state.window.title = $('MoneyMoney Cospend Setup');
  state.window.releasedWhenClosed = false;
  state.window.level = $.NSFloatingWindowLevel;
  state.window.center;
  state.target = $.MMCWizardTarget.alloc.init;
  state.window.delegate = state.target;
  state.buffer = $.NSMutableData.data;
  state.stdin = $.NSFileHandle.fileHandleWithStandardInput;
  $.NSNotificationCenter.defaultCenter.addObserverSelectorNameObject(
    state.target, 'dataReady:', $.NSFileHandleReadCompletionNotification, state.stdin);
  state.stdin.readInBackgroundAndNotify;
  if (state.check) {
    // Real events only reach a window that is on screen. With --check it is on screen but fully
    // transparent, lets the user's own clicks pass through, and never takes focus. Moving it off
    // the displays does not work: AppKit pulls it back on screen, and the move races the events.
    state.window.alphaValue = 0;
    state.window.hasShadow = false;
    state.window.ignoresMouseEvents = true;
    state.window.orderFrontRegardless;
    state.window.makeKeyWindow;
    waitUntilOnScreen(app);
  } else {
    app.activateIgnoringOtherApps(true);
    state.window.makeKeyAndOrderFront(null);
  }
  emit({ event: 'ready' });
  while (!state.done) {
    var ev = nextEvent(app, 0.1);
    if (ev) { app.sendEvent(ev); }
  }
  state.window.orderOut(null);
  emit({ event: 'bye' });
}
