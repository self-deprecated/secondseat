//@ pragma UseQApplication
// What a person sees and presses during a session. Started by the broker (panel.py), which owns all
// state. This process only draws the last message and sends back what was pressed or typed.
import QtQuick
import QtQuick.Effects
import Quickshell
import Quickshell.Io
import Quickshell.Wayland

ShellRoot {
    id: root
    property var state: ({})
    readonly property var card: state.card ?? null
    readonly property var sessions: state.sessions ?? []
    readonly property string kind: card?.kind ?? ""
    readonly property bool asking: kind === "ask"
    readonly property bool confirming: kind === "confirm"
    readonly property bool prompting: kind === "prompt"
    readonly property bool chatting: prompting || kind === "reply"
    readonly property bool secret: kind === "reply" && card.secret === true
    readonly property bool listening: prompting && card.listening === true
    readonly property bool hearing: prompting && card.hearing === true
    readonly property int heardId: card?.heard_id ?? 0
    readonly property bool shield: state.shield === true
    readonly property bool open: card !== null || sessions.length > 0
    readonly property color violet: "#8f7bff"
    readonly property color mint: "#5ff3c1"
    readonly property color amber: "#ffbe51"
    readonly property color rose: "#ff7798"
    readonly property color faint: "#8e86b4"
    readonly property color ink: "#e9e5ff"
    readonly property var screen: Quickshell.screens.find(s => s.name === state.screen) ?? Quickshell.screens[0] ?? null

    readonly property bool aside: prompting && card.left === true  // the person went to another window meanwhile
    property string ahead: ""  // typed on a question, until the prompt can take it
    readonly property bool answering: state.focused === true
    onAnsweringChanged: Qt.callLater(takeKeys)
    onSecretChanged: Qt.callLater(takeKeys)
    onHeardIdChanged: if (heardId) chat.take(card.heard ?? "")
    onKindChanged: { if (chatting) chat.reset(); else chat.fill(""); Qt.callLater(takeKeys); }

    Timer {
        // Set aside half-written, to look something up in another window.
        running: root.aside && edit.text !== ""
        interval: 3000
        repeat: true
        triggeredOnStart: true
        onTriggered: root.press("hold")
    }

    // Later, because a field that is not visible yet cannot have the keyboard.
    function takeKeys() {
        if (answering) question.forceActiveFocus();
        else if (secret) key.forceActiveFocus();
        else if (chatting) {
            edit.forceActiveFocus();
            if (ahead) { edit.insert(0, ahead); edit.cursorPosition = edit.length; ahead = ""; }
        }
        else glow.forceActiveFocus();
    }
    function send(message) {
        socket.write(JSON.stringify(message) + "\n");
        socket.flush();
    }
    function press(name, session) { root.send({ press: name, session: session ?? card?.session ?? null, card: card?.id ?? null }); }
    function tint(phase) {
        return phase === "paused" || phase === "hand" ? amber : phase === "yours" || phase === "done" ? mint
            : phase === "stopped" ? rose : violet;
    }

    Socket {
        id: socket
        path: Quickshell.env("SECONDSEAT_PANEL")
        connected: true
        parser: SplitParser { onRead: line => root.state = JSON.parse(line) }
        onConnectionStateChanged: if (!connected) Qt.quit()
        onError: Qt.quit()
    }

    // A quiet edge light while an agent is working on this screen. It takes no input, except as a
    // shield over an application that shares the person's own keyboard and mouse with the agent.
    // The first movement or key goes to the broker, which removes the shield. Escape stops.
    PanelWindow {
        screen: root.screen
        visible: root.state.glow === true || root.shield || glow.opacity > 0.01
        anchors { top: true; bottom: true; left: true; right: true }
        exclusionMode: ExclusionMode.Ignore
        color: "transparent"
        mask: Region { item: root.shield ? glow : null }
        WlrLayershell.layer: WlrLayer.Top
        WlrLayershell.keyboardFocus: root.shield ? WlrKeyboardFocus.Exclusive : WlrKeyboardFocus.None
        WlrLayershell.namespace: "secondseat-glow"
        Item {
            id: glow
            anchors.fill: parent
            opacity: root.state.glow === true ? 1 : 0
            Behavior on opacity { NumberAnimation { duration: 450; easing.type: Easing.InOutQuad } }
            focus: true
            Keys.onPressed: event => root.press(event.key === Qt.Key_Escape ? "stop" : "touch")
            MouseArea {
                id: cover
                property point first
                anchors.fill: parent
                enabled: root.shield
                hoverEnabled: true
                acceptedButtons: Qt.AllButtons
                onEnabledChanged: first = Qt.point(-1, -1)
                // The shield can appear under a resting pointer, which is not a movement.
                onPositionChanged: mouse => {
                    if (first.x < 0) first = Qt.point(mouse.x, mouse.y);
                    else if (Math.abs(mouse.x - first.x) + Math.abs(mouse.y - first.y) > 5) root.press("touch");
                }
                onPressed: root.press("touch")
                onWheel: root.press("touch")
            }
            Repeater {
                model: 4
                Rectangle {
                    required property int index
                    readonly property bool flat: index < 2
                    width: flat ? parent.width : 30
                    height: flat ? 30 : parent.height
                    x: index === 3 ? parent.width - width : 0
                    y: index === 1 ? parent.height - height : 0
                    gradient: Gradient {
                        orientation: flat ? Gradient.Vertical : Gradient.Horizontal
                        GradientStop { position: index % 2 ? 1 : 0; color: Qt.alpha(root.violet, 0.5) }
                        GradientStop { position: 0.5; color: Qt.alpha(root.violet, 0.13) }
                        GradientStop { position: index % 2 ? 0 : 1; color: Qt.alpha(root.violet, 0) }
                    }
                }
            }
        }
    }

    component Pill: Rectangle {
        id: pill
        property string label
        property color ink: root.ink
        property bool strong: false
        property bool tall: false
        property bool chosen: false
        signal clicked
        width: text.implicitWidth + 28
        height: tall ? 36 : 30
        radius: height / 2
        color: strong ? (area.containsMouse ? Qt.lighter(root.violet, 1.12) : root.violet)
            : Qt.alpha(ink, area.containsMouse ? 0.24 : 0.1)
        border.color: chosen ? "white" : strong ? "transparent" : Qt.alpha(ink, 0.22)
        border.width: chosen ? 2 : 1
        scale: area.pressed ? 0.96 : 1
        Behavior on color { ColorAnimation { duration: 120 } }
        Behavior on scale { NumberAnimation { duration: 90 } }
        Text {
            id: text
            anchors.centerIn: parent
            text: pill.label
            color: pill.strong ? "#120d2b" : pill.ink
            font { pixelSize: 14; weight: Font.DemiBold }
        }
        MouseArea {
            id: area
            anchors.fill: parent
            hoverEnabled: true
            cursorShape: Qt.PointingHandCursor
            onClicked: pill.clicked()
        }
    }

    component Round: Rectangle {
        id: round
        property string label
        property color ink: root.ink
        signal clicked
        width: 32
        height: 32
        radius: 16
        color: Qt.alpha(ink, over.containsMouse ? 0.24 : 0.1)
        Text { anchors.centerIn: parent; text: round.label; color: round.ink; font { pixelSize: 14; weight: Font.Bold } }
        MouseArea { id: over; anchors.fill: parent; hoverEnabled: true; cursorShape: Qt.PointingHandCursor; onClicked: round.clicked() }
    }

    // The shadow belongs to a plain rectangle behind the content, so that nothing that moves has to blur it again.
    component Glass: Item {
        id: glass
        property color edge: root.violet
        property real radius: 24
        Rectangle {
            anchors.fill: parent
            radius: glass.radius
            color: "#f2130f22"
            border.color: Qt.alpha(glass.edge, 0.55)
            border.width: 1
            layer.enabled: true
            layer.effect: MultiEffect {
                shadowEnabled: true
                shadowColor: "#05030f"
                shadowOpacity: 0.55
                shadowBlur: 0.9
                shadowVerticalOffset: 5
            }
        }
    }

    PanelWindow {
        id: window
        screen: root.screen
        visible: root.open
        anchors.top: true
        // Over the desktop bar where there is one, so that it covers little of the application.
        exclusionMode: ExclusionMode.Ignore
        // Sized for the largest content, so that growing never resizes the surface. Only the stack takes input.
        implicitWidth: 660
        implicitHeight: 720
        color: "transparent"
        mask: Region { item: stack }
        WlrLayershell.layer: WlrLayer.Overlay
        // A question of the agent listens for the answer, but does not take the keyboard for it.
        // Only once its first frame is out. A change of mind before that gets lost, and Niri gives the keyboard to
        // a new panel that would only like to have it on demand.
        property bool drawn: false
        onBackingWindowVisibleChanged: drawn = false
        Connections {
            target: stack.Window.window
            enabled: !window.drawn
            function onFrameSwapped() { window.drawn = window.backingWindowVisible; }
        }
        WlrLayershell.keyboardFocus: !window.drawn ? WlrKeyboardFocus.None
            : root.prompting && root.card.unasked !== true || root.secret || root.answering ? WlrKeyboardFocus.Exclusive
            : root.chatting && !root.aside ? WlrKeyboardFocus.OnDemand : WlrKeyboardFocus.None
        WlrLayershell.namespace: "secondseat-panel"

        // While recordings are kept, it says so.
        Rectangle {
            visible: root.state.debug === true
            anchors { top: stack.bottom; topMargin: 6; horizontalCenter: stack.horizontalCenter }
            width: kept.implicitWidth + 20
            height: 22
            radius: 11
            color: "#e0130f22"
            Text { id: kept; anchors.centerIn: parent; text: "● Recording for debugging"; color: "#b9b1da"; font.pixelSize: 11 }
        }
        Column {
            id: stack
            anchors.horizontalCenter: parent.horizontalCenter
            y: 3
            spacing: 6

            Glass {
                id: sheet
                visible: root.card !== null
                anchors.horizontalCenter: parent.horizontalCenter
                edge: root.listening ? root.mint : root.asking || root.confirming ? root.amber
                    : root.card?.error ? root.rose : root.violet
                width: root.chatting ? 580 : 520
                height: root.chatting ? chat.implicitHeight + 30 : question.implicitHeight + 40
                radius: 24
                Behavior on height { enabled: sheet.visible; NumberAnimation { duration: 200; easing.type: Easing.OutCubic } }
                onVisibleChanged: if (visible) appear.restart()
                ParallelAnimation {
                    id: appear
                    NumberAnimation { target: sheet; property: "scale"; from: 0.94; to: 1; duration: 200; easing.type: Easing.OutBack }
                    NumberAnimation { target: sheet; property: "opacity"; from: 0; to: 1; duration: 140 }
                }

                // The person's request, and the answer to it.
                Column {
                    id: chat
                    property bool attach: false
                    property bool fresh: false
                    property bool filling: false
                    property bool spoken: false
                    property bool details: false
                    // For a person who has turned to something else, one line until they point at it.
                    property bool opened: false
                    readonly property bool slim: root.kind === "reply" && root.card.aside === true && !root.secret && !opened
                    property var earlier: []  // requests of this login, for the arrow keys
                    property int back: 0

                    function recall(step) {
                        back = Math.max(0, Math.min(earlier.length, back + step));
                        fill(back ? earlier[earlier.length - back] : "");
                    }
                    visible: root.chatting
                    x: 20
                    y: 15
                    width: 540
                    spacing: 11

                    function fill(words) {
                        filling = true;
                        edit.text = words;
                        edit.cursorPosition = words.length;
                        filling = false;
                    }
                    function reset() {
                        // A follow-up that is being typed stays when the hotkey turns the answer into a prompt.
                        if (!root.prompting || !edit.text) { fill(""); spoken = false; }
                        attach = fresh = details = opened = false;
                        key.text = "";
                        countdown.stop();
                    }
                    // What was heard goes out by itself after a moment. Any key keeps it for editing.
                    function take(words) {
                        if (!words) return;
                        fill(words);
                        spoken = true;
                        countdown.restart();
                    }
                    function submit() {
                        countdown.stop();
                        const words = edit.text.trim();
                        if (!words) return;
                        root.send({ submit: words, attach: attach, fresh: fresh, spoken: spoken });
                        earlier = earlier.filter(e => e !== words).concat([words]).slice(-30);
                        back = 0;
                        fill("");
                    }

                    HoverHandler { id: reading; enabled: root.kind === "reply"; onHoveredChanged: if (hovered) chat.opened = true }
                    Timer { running: reading.hovered; repeat: true; interval: 2000; triggeredOnStart: true; onTriggered: root.press("hold") }

                    Flickable {
                        visible: answer.text !== ""
                        width: parent.width
                        height: chat.slim ? 22 : Math.min(answer.implicitHeight, 330)
                        contentHeight: answer.implicitHeight
                        clip: true
                        boundsBehavior: Flickable.StopAtBounds
                        TextEdit {
                            id: answer
                            width: parent.width
                            readonly property string whole: root.chatting ? (root.card.error || root.card.reply || "") : ""
                            readonly property string first: whole.split("\n")[0]
                            text: !chat.slim ? whole : first.length > 66 ? first.slice(0, 64).trim() + " …" : first + (first === whole ? "" : " …")
                            textFormat: TextEdit.PlainText
                            readOnly: true
                            selectByMouse: true
                            selectionColor: root.violet
                            color: root.card?.error ? root.rose : "white"
                            wrapMode: TextEdit.Wrap
                            font { pixelSize: 16; weight: Font.Medium }
                        }
                    }
                    Text {
                        visible: root.kind === "reply" && !chat.slim && (root.card.opened ?? 0) > 0
                        text: root.card?.opened === 1 ? "Close the window it opened" : "Close the " + root.card?.opened + " windows it opened"
                        color: tidy.containsMouse ? root.ink : root.faint
                        font { pixelSize: 13; underline: true }
                        MouseArea { id: tidy; anchors.fill: parent; hoverEnabled: true; cursorShape: Qt.PointingHandCursor; onClicked: root.press("tidy") }
                    }
                    // What it did, for a second look.
                    Text {
                        visible: root.kind === "reply" && !chat.slim && (root.card.trail?.length ?? 0) > 0
                        width: parent.width
                        text: chat.details ? root.card.trail.map(t => "·  " + t).join("\n")
                            : root.card?.trail?.length + (root.card?.trail?.length === 1 ? " step" : " steps") + "  ⌄"
                        textFormat: Text.PlainText
                        color: root.faint
                        wrapMode: Text.Wrap
                        maximumLineCount: 16
                        elide: Text.ElideRight
                        font.pixelSize: 13
                        MouseArea { anchors.fill: parent; cursorShape: Qt.PointingHandCursor; onClicked: chat.details = !chat.details }
                    }
                    Row {
                        visible: root.secret
                        width: parent.width
                        spacing: 12
                        Rectangle {
                            width: parent.width - 44
                            height: 34
                            radius: 10
                            color: Qt.alpha(root.ink, 0.08)
                            border.color: Qt.alpha(root.ink, 0.25)
                            TextInput {
                                id: key
                                anchors { fill: parent; leftMargin: 12; rightMargin: 12 }
                                verticalAlignment: TextInput.AlignVCenter
                                echoMode: TextInput.Password
                                color: "white"
                                clip: true
                                font.pixelSize: 15
                                onAccepted: if (text.trim()) root.send({ secret: text.trim() })
                                Keys.onEscapePressed: root.press("close")
                                Text {
                                    visible: key.text === ""
                                    anchors.verticalCenter: parent.verticalCenter
                                    text: "Paste the key and press Enter"
                                    color: root.faint
                                    font.pixelSize: 15
                                }
                            }
                        }
                        Round { label: "✕"; onClicked: root.press("close") }
                    }
                    Row {
                        visible: !root.secret && !chat.slim
                        width: parent.width
                        spacing: 12
                        // Bars that follow the voice. Press to start or end listening.
                        Item {
                            id: bars
                            width: 26
                            height: 32
                            Row {
                                height: parent.height
                                spacing: 3
                                Repeater {
                                    model: 5
                                    Rectangle {
                                        required property int index
                                        readonly property real gain: [0.5, 0.8, 1, 0.75, 0.45][index]
                                        anchors.verticalCenter: parent.verticalCenter
                                        width: 3
                                        radius: 1.5
                                        color: root.listening ? root.mint : root.violet
                                        height: root.listening ? 5 + 25 * gain * (root.card.level ?? 0) : 5
                                        opacity: root.hearing ? pulse.value : 1
                                        Behavior on height { NumberAnimation { duration: 110 } }
                                    }
                                }
                            }
                            MouseArea {
                                anchors.fill: parent
                                enabled: root.prompting
                                cursorShape: Qt.PointingHandCursor
                                onClicked: { countdown.stop(); root.send({ listen: !root.listening }); }
                            }
                            SequentialAnimation {
                                id: pulse
                                property real value: 1
                                running: root.hearing
                                loops: Animation.Infinite
                                NumberAnimation { target: pulse; property: "value"; to: 0.3; duration: 350 }
                                NumberAnimation { target: pulse; property: "value"; to: 1; duration: 350 }
                            }
                        }
                        TextEdit {
                            id: edit
                            height: Math.min(260, Math.max(implicitHeight, hint.visible ? hint.implicitHeight : 0))
                            clip: true
                            width: parent.width - bars.width - ask.width - 24 - (close.visible ? 44 : 0)
                            y: 5
                            color: "white"
                            wrapMode: TextEdit.Wrap
                            textFormat: TextEdit.PlainText
                            selectByMouse: true
                            selectionColor: root.violet
                            font.pixelSize: 17
                            focus: true
                            MouseArea { anchors.fill: parent; enabled: root.aside; onClicked: root.press("return") }
                            onTextChanged: if (!chat.filling) {
                                chat.spoken = false;
                                if (root.listening || root.hearing) root.send({ listen: false });
                                else if (root.kind === "reply") root.press("hold");
                                // A paste can hold any amount of text.
                                if (text.length > 7900) chat.fill(text.slice(0, 7900));
                            }
                            Keys.onPressed: event => {
                                const sending = countdown.running;
                                countdown.stop();
                                if (event.key === Qt.Key_Escape) {
                                    // The first Escape only holds back what is about to be sent.
                                    if (!sending) root.press(root.prompting ? "cancel" : "close");
                                    event.accepted = true;
                                } else if (event.key === Qt.Key_Tab) {
                                    if (root.card?.window) chat.attach = !chat.attach;
                                    event.accepted = true;
                                } else if (event.key === Qt.Key_Up && (chat.back || !edit.text) || event.key === Qt.Key_Down && chat.back) {
                                    if (root.listening) root.send({ listen: false });
                                    chat.recall(event.key === Qt.Key_Up ? 1 : -1);
                                    event.accepted = true;
                                } else if (event.key === Qt.Key_N && event.modifiers & Qt.ControlModifier) {
                                    if (root.card?.resume) chat.fresh = !chat.fresh;
                                    event.accepted = true;
                                } else if ((event.key === Qt.Key_Return || event.key === Qt.Key_Enter) && !(event.modifiers & Qt.ShiftModifier)) {
                                    chat.submit();
                                    event.accepted = true;
                                }
                            }
                            Text {
                                id: hint
                                visible: edit.text === ""
                                width: parent.width
                                // The words appear while they are spoken.
                                text: root.card?.partial ? root.card.partial : root.hearing ? "One moment…"
                                    : root.listening ? "Listening. You can also type."
                                    : root.kind === "reply" ? "Ask a follow-up" : "What should I do?"
                                textFormat: Text.PlainText
                                wrapMode: Text.Wrap
                                color: root.card?.partial ? "#cfc9ee" : root.faint
                                font.pixelSize: 17
                            }
                        }
                        Rectangle {
                            id: ask
                            width: 32
                            height: 32
                            radius: 16
                            color: edit.text.trim() ? root.violet : Qt.alpha(root.violet, 0.2)
                            Text { anchors.centerIn: parent; text: "↑"; color: "#120d2b"; font { pixelSize: 18; weight: Font.Bold } }
                            MouseArea { anchors.fill: parent; cursorShape: Qt.PointingHandCursor; onClicked: chat.submit() }
                        }
                        Round { id: close; visible: !root.prompting; label: "✕"; onClicked: root.press("close") }
                    }
                    // Runs down before words that were heard are sent.
                    Rectangle {
                        visible: countdown.running
                        height: 2
                        radius: 1
                        color: root.mint
                        NumberAnimation on width {
                            id: countdown
                            running: false
                            from: 540
                            to: 0
                            duration: 700
                            onFinished: chat.submit()
                        }
                    }
                    Row {
                        visible: !root.secret && !chat.slim
                        spacing: 8
                        Repeater {
                            model: root.prompting ? [
                                { on: chat.attach, text: root.card.window ? (chat.attach ? "Can use  " : "Tab to attach  ") + root.card.window : "", flip: () => chat.attach = !chat.attach },
                                { on: false, text: root.card.resume ? (chat.fresh ? "New conversation" : "Continues the last one  ·  Ctrl+N for new") : "", flip: () => chat.fresh = !chat.fresh }
                            ].filter(c => c.text) : []
                            Rectangle {
                                required property var modelData
                                width: Math.min(270, chip.implicitWidth + 22)
                                height: 24
                                radius: 12
                                color: modelData.on ? Qt.alpha(root.mint, 0.18) : "transparent"
                                border.color: Qt.alpha(modelData.on ? root.mint : root.faint, 0.5)
                                Text {
                                    id: chip
                                    anchors.verticalCenter: parent.verticalCenter
                                    x: 11
                                    width: Math.min(implicitWidth, 248)
                                    elide: Text.ElideRight
                                    text: modelData.text
                                    textFormat: Text.PlainText
                                    color: modelData.on ? root.mint : "#a49dc6"
                                    font.pixelSize: 12
                                }
                                MouseArea { anchors.fill: parent; cursorShape: Qt.PointingHandCursor; onClicked: modelData.flip() }
                            }
                        }
                        Text {
                            height: 24
                            verticalAlignment: Text.AlignVCenter
                            text: countdown.running ? "Sending. Press any key to edit." : root.prompting && !root.aside && root.card.window && root.card.resume ? ""
                                : edit.activeFocus ? "Enter to send · Esc to close" : "Press the hotkey to continue"
                            color: "#746d96"
                            font.pixelSize: 12
                        }
                    }
                }

                // The approval card, and a check before one important step. With the keyboard after the hotkey.
                Column {
                    id: question
                    property int choice: 0
                    readonly property var choices: root.asking ? ["watch", "background", "deny"]
                        : root.card?.general ? ["allow", "always", "deny"] : ["allow", "deny"]
                    visible: root.asking || root.confirming
                    onVisibleChanged: choice = 0
                    x: 24
                    y: 20
                    width: 472
                    spacing: 14
                    Keys.onPressed: event => {
                        if (root.ahead && (event.key === Qt.Key_Return || event.key === Qt.Key_Enter)) { event.accepted = true; return; }
                        const step = { [Qt.Key_Left]: -1, [Qt.Key_Right]: 1, [Qt.Key_Tab]: 1, [Qt.Key_Backtab]: -1 }[event.key];
                        if (step) choice = (choice + step + choices.length) % choices.length;
                        else if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter) root.press(choices[choice]);
                        else if (event.key === Qt.Key_Escape) root.press("deny");
                        else if (event.text.trim() && !(event.modifiers & (Qt.ControlModifier | Qt.AltModifier))) {
                            // Somebody who types has something else to say. Their Enter must not become a yes.
                            if (!root.ahead) root.press("instead");
                            root.ahead += event.text;
                        } else if (root.ahead && event.key === Qt.Key_Space) root.ahead += " ";
                        event.accepted = true;
                    }
                    Row {
                        width: parent.width
                        Text {
                            width: parent.width - more.width
                            text: root.confirming ? "Before I continue" : "An agent wants to use your computer"
                            color: root.amber
                            font { pixelSize: 13; weight: Font.DemiBold }
                        }
                        Text {
                            id: more
                            text: root.card?.waiting > 0 ? root.card.waiting + " more waiting" : ""
                            color: root.faint
                            font.pixelSize: 13
                        }
                    }
                    Flickable {
                        id: page
                        width: parent.width
                        contentWidth: width
                        height: Math.min(wording.implicitHeight, 400)
                        contentHeight: wording.implicitHeight
                        clip: true
                        boundsBehavior: Flickable.StopAtBounds
                        // All of what is to be allowed has to be readable, and the buttons stay in reach.
                        Text {
                            id: wording
                            width: parent.width - (implicitHeight > 400 ? 12 : 0)
                            text: root.confirming ? (root.card.say ?? "") : (root.card?.goal ?? "")
                            textFormat: Text.PlainText
                            color: "white"
                            wrapMode: Text.WrapAtWordBoundaryOrAnywhere
                            font { pixelSize: text.length > 110 ? 14 : 18; weight: Font.DemiBold }
                        }
                        Rectangle {
                            visible: wording.implicitHeight > 400
                            x: page.width - 4
                            y: page.contentY + page.contentY / page.contentHeight * 400
                            width: 4
                            height: 400 * 400 / page.contentHeight
                            radius: 2
                            color: root.faint
                        }
                    }
                    Flow {
                        visible: root.asking
                        width: parent.width
                        spacing: 16
                        Repeater {
                            model: root.asking ? root.card.apps : []
                            Row {
                                required property var modelData
                                spacing: 7
                                Image {
                                    width: 22; height: 22
                                    sourceSize: Qt.size(44, 44)
                                    source: modelData.icon.startsWith("/") ? "file://" + modelData.icon : Quickshell.iconPath(modelData.icon, true)
                                    visible: status === Image.Ready
                                }
                                Text {
                                    anchors.verticalCenter: parent.verticalCenter
                                    text: modelData.name
                                    textFormat: Text.PlainText
                                    color: "#d9d3f5"
                                    font.pixelSize: 14
                                }
                            }
                        }
                    }
                    Text {
                        visible: root.asking
                        width: parent.width
                        wrapMode: Text.Wrap
                        text: (root.card?.open_windows ? "Includes windows of these apps that are already open. " : "Only windows it opens itself. ")
                            + "Ends after " + root.card?.minutes + " minutes at most."
                        color: "#a49dc6"
                        font.pixelSize: 13
                    }
                    Row {
                        spacing: 10
                        Repeater {
                            model: question.choices
                            Pill {
                                required property string modelData
                                required property int index
                                tall: true
                                label: ({ watch: "Watch", background: "In background", allow: "Allow", always: "Allow all for this task", deny: root.asking ? "Not now" : "Don't do this" })[modelData]
                                strong: index === 0
                                chosen: root.answering && question.choice === index
                                ink: modelData === "deny" ? root.rose : root.ink
                                onClicked: root.press(modelData)
                            }
                        }
                    }
                }
            }

            // One line for each session that is running.
            Repeater {
                model: root.sessions.length
                Glass {
                    id: capsule
                    required property int index
                    readonly property var s: root.sessions[index] ?? ({})
                    readonly property string phase: s.phase ?? ""
                    readonly property bool active: phase === "working" || phase === "thinking"
                    readonly property bool over: phase === "done" || phase === "stopped"
                    edge: root.tint(phase)
                    anchors.horizontalCenter: parent.horizontalCenter
                    width: Math.min(640, line.implicitWidth + 26)
                    // Instructions for the person are shown whole.
                    readonly property real base: phase === "hand" ? Math.max(44, say.implicitHeight + 24) : 44
                    height: base + (peek.hovered && s.trail?.length > 1 && !over ? past.implicitHeight + 8 : 0)
                    radius: 22
                    Behavior on width { NumberAnimation { duration: 220; easing.type: Easing.OutCubic } }
                    Behavior on height { NumberAnimation { duration: 200; easing.type: Easing.OutCubic } }
                    NumberAnimation on opacity { from: 0; to: 1; duration: 180 }
                    HoverHandler { id: peek }

                    Row {
                        id: line
                        x: 13
                        height: capsule.base
                        spacing: 11
                        Item {
                            width: 22; height: 22
                            anchors.verticalCenter: parent.verticalCenter
                            Rectangle {
                                id: halo
                                anchors.centerIn: parent
                                width: 22; height: 22; radius: 11
                                color: Qt.alpha(root.tint(capsule.phase), 0.28)
                                // In a few steps. A smooth one would redraw the screen sixty times a second.
                                Timer {
                                    property int beat: 0
                                    running: capsule.active
                                    repeat: true
                                    interval: capsule.phase === "thinking" ? 220 : 140
                                    onTriggered: { beat = (beat + 1) % 10; halo.scale = 0.88 + 0.27 * Math.sin(beat / 10 * 2 * Math.PI); }
                                }
                            }
                            Rectangle {
                                anchors.centerIn: parent
                                width: 11; height: 11; radius: 5.5
                                color: root.tint(capsule.phase)
                                Behavior on color { ColorAnimation { duration: 250 } }
                            }
                        }
                        Text {
                            id: say
                            anchors.verticalCenter: parent.verticalCenter
                            // Steady during the work, so that Pause and Stop stay where they are.
                            width: capsule.over ? Math.min(implicitWidth, 560) : capsule.phase === "hand" ? Math.min(implicitWidth, 380)
                                : 290 - (capsule.s.where === "background" ? 60 : 0) - (root.state.mic === true ? 38 : 0)
                            property string next: capsule.s.say ?? ""
                            textFormat: Text.PlainText
                            color: "white"
                            elide: Text.ElideRight
                            wrapMode: capsule.phase === "hand" ? Text.Wrap : Text.NoWrap
                            maximumLineCount: capsule.phase === "hand" ? 8 : 1
                            font { pixelSize: 15; weight: Font.Medium }
                            onNextChanged: swap.restart()
                            SequentialAnimation {
                                id: swap
                                NumberAnimation { target: say; property: "opacity"; to: 0; duration: 80 }
                                ScriptAction { script: say.text = say.next }
                                NumberAnimation { target: say; property: "opacity"; to: 1; duration: 140 }
                            }
                        }
                        Text {
                            visible: !capsule.over && capsule.phase !== "hand"
                            width: 36
                            horizontalAlignment: Text.AlignRight
                            anchors.verticalCenter: parent.verticalCenter
                            text: capsule.phase === "working" && (capsule.s.total ?? 0) > 1 ? capsule.s.step + "/" + capsule.s.total : ""
                            color: root.faint
                            font { pixelSize: 13; features: ({ "tnum": 1 }) }
                        }
                        Row {
                            visible: !capsule.over
                            anchors.verticalCenter: parent.verticalCenter
                            spacing: 8
                            // Says "stop", "wait" or "continue" are understood. Press to turn the microphone off.
                            Round {
                                visible: capsule.s.own === true && capsule.active
                                         && root.state.mic === true
                                width: 30; height: 30
                                ink: root.mint
                                label: "●"
                                onClicked: root.press("mic", capsule.s.id)
                            }
                            Pill { visible: capsule.phase === "hand"; label: "Done"; strong: true; onClicked: root.press("done", capsule.s.id) }
                            Pill { visible: capsule.s.where === "background"; label: "Show me"; onClicked: root.press("show", capsule.s.id) }
                            Pill {
                                visible: capsule.phase !== "hand"
                                label: capsule.phase === "paused" ? "Resume" : "Pause"
                                ink: capsule.phase === "paused" ? root.mint : root.ink
                                onClicked: root.press(capsule.phase === "paused" ? "resume" : "pause", capsule.s.id)
                            }
                            Pill { label: "Stop"; ink: root.rose; onClicked: root.press("stop", capsule.s.id) }
                        }
                    }
                    Text {
                        id: past
                        visible: capsule.height > capsule.base + 6
                        clip: true
                        height: capsule.height - capsule.base - 4
                        x: 46
                        y: capsule.base - 2
                        width: capsule.width - 66
                        text: (capsule.s.trail ?? []).slice(0, -1).join("\n")
                        textFormat: Text.PlainText
                        color: "#a49dc6"
                        elide: Text.ElideRight
                        font.pixelSize: 13
                        lineHeight: 1.25
                    }
                }
            }
        }
    }
}
