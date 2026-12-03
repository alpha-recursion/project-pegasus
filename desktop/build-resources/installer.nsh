; Register pegasus:// for this user at install, and remove it at uninstall
; (docs/DESKTOP-PLAN.md, phase 6/7). electron-builder's `protocols` setting did
; not write the key for a per-user NSIS install, and registering from the app at
; runtime would leave a key behind that nothing cleans up.

!macro customInstall
  WriteRegStr HKCU "Software\Classes\pegasus" "" "URL:Pegasus link"
  WriteRegStr HKCU "Software\Classes\pegasus" "URL Protocol" ""
  WriteRegStr HKCU "Software\Classes\pegasus\DefaultIcon" "" "$INSTDIR\Pegasus.exe,0"
  WriteRegStr HKCU "Software\Classes\pegasus\shell\open\command" "" '"$INSTDIR\Pegasus.exe" "%1"'
!macroend

!macro customUnInstall
  DeleteRegKey HKCU "Software\Classes\pegasus"
!macroend
