-- SRawFujiLUT Panel
-- Opens the SRawFujiLUT HTML panel on the raw files of the images selected in Capture One.
--   * Capture One  > Scripts > SRawFujiLUT Panel   (uses the current selection)
--   * Image > Open With > SRawFujiLUT Panel.app    (droplet: the files it is given)
-- install.sh fills in the two properties below and compiles this file with osacompile.

property pythonPath : "@PYTHON@"
property shellPath : "@PATH@"

on run
	set rawPaths to {}
	tell application "Capture One"
		set theVariants to get selected variants
		repeat with thisVariant in theVariants
			try
				set thisParent to thisVariant's parent image
				set thisFile to POSIX path of (thisParent's file as alias)
				if rawPaths does not contain thisFile then set end of rawPaths to thisFile
			end try
		end repeat
	end tell
	launchPanel(rawPaths)
end run

on open theItems
	set rawPaths to {}
	repeat with thisItem in theItems
		set end of rawPaths to POSIX path of thisItem
	end repeat
	launchPanel(rawPaths)
end open

on launchPanel(rawPaths)
	set args to ""
	repeat with p in rawPaths
		set args to args & " " & quoted form of (p as text)
	end repeat
	set logDir to (POSIX path of (path to home folder)) & "Library/Logs/SRawFujiLUT"
	-- background the server; output to a log so do shell script returns at once
	do shell script "mkdir -p " & quoted form of logDir & "; export PATH=" & quoted form of shellPath & ¬
		"; nohup " & quoted form of pythonPath & " -m srawfujilut panel" & args & ¬
		" > " & quoted form of (logDir & "/panel.log") & " 2>&1 &"
end launchPanel
