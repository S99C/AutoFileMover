# AutoFileMover
Monitors file in an incoming folder, and tarnsfers it to other folders based on some rules and logs the process.

The system watches IncomingUploads, waits until a file is stable, then processes it one at a time. ZIP files must be named like Name~~category.zip; the text before ~~ becomes the destination folder name, and the category decides whether it goes under Movies, Shows, Documents, or Other. Non-ZIP files go directly to Other. Existing files are not overwritten; duplicates are skipped. If something fails, the original file is moved to Failed, and successful ZIPs are deleted only after verification.

### v1.1
1. Merged configuration into a single "config.json" file.
2. Added decentralized configurable routing destinations.
3. Improved deployment flexibility.
4. Added a rudimentary notification system (for Windows only, at this point).

* Health Dashboard not added in this version.

#### Not tested in v1.1-
Known issue (from v1.0):
* Two consecutive files (Zip or non-Zip) with same name **in the same session**, may not trigger the code to operate on them in any way - not failed, not moved to others, not logged, nothing. Almost like nothing is present in the "IncomingUploads" folder.

NOTE (from v1.0):
* If a zip category is not defined in "routes.json", even after following correct naming scheme, a Zip file will be moved to "Failed" folder, instead of "Other" folder.
* If two consecutive Zip files with invalid or non-existing category with exact same name is transferred to "IncomingUploads" folder in different sessions, both will be failed but the later one may have the file name appended to Zip name in failed folder.

Known issue (v1.1):
1. Notifications may not show all or accurate file names. Just take it as a hint of completion of operation.


### v1.0
Right now, the working code uses current JSON setup, where settings.json stores the main paths and timing values, and routes.json maps categories to folders. It currently supports movie, document, show, and fallback. New paths and categories can be simply added by adding/changing the paths in JSON.

In Upcoming versions:
1. Code cleanup and combine or segregate the config files in a cleaner way.
2. Some form of notification.
3. Health Dashboard for monitoring remotely.

Known issue -
* Two consecutive files (Zip or non-Zip) with same name **in the same session**, may not trigger the code to operate on them in any way - not failed, not moved to others, not logged, nothing. Almost like nothing is present in the "IncomingUploads" folder.

NOTE -
* If a zip category is not defined in "routes.json", even after following correct naming scheme, a Zip file will be moved to "Failed" folder, instead of "Other" folder.
* If two consecutive Zip files with invalid or non-existing category with exact same name is transferred to "IncomingUploads" folder in different sessions, both will be failed but the later one may have the file name appended to Zip name in failed folder.
