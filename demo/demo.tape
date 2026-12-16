# herdr-park demo: hibernate idle Claude tabs, watch the memory drop, look inside one and resume it, then resume
# another from the picker.
Output demo.mp4
Output demo.gif

Set Shell "zsh"
Set FontSize 15
Set Width 1280
Set Height 720
Set Padding 12
Set Theme "Catppuccin Mocha"
Set TypingSpeed 40ms
Set CursorBlink false

Hide
Type "herdr session attach demo"
Enter
Sleep 4s
Show

Sleep 1s
Type "# 3 idle Claude tabs holding memory"
Sleep 300ms
Enter
Sleep 500ms
Type "herdr-park hibernate-idle -y"
Sleep 500ms
Enter
Sleep 9s

Ctrl+B
Type "2"
Sleep 3.5s
Enter
Sleep 5s

Ctrl+B
Type "1"
Sleep 1s
Ctrl+B
Type "u"
Sleep 1.5s
Type "flaky"
Sleep 1s
Enter
Sleep 5s
