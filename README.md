# AutoFileMover
Monitors file in an incoming folder, and tarnsfers it to other folders based on some rules and logs the process.

The system watches IncomingUploads, waits until a file is stable, then processes it one at a time. ZIP files must be named like Name~~category.zip; the text before ~~ becomes the destination folder name, and the category decides whether it goes under Movies, Shows, Documents, or Other. Non-ZIP files go directly to Other. Existing files are not overwritten; duplicates are skipped. If something fails, the original file is moved to Failed, and successful ZIPs are deleted only after verification.

Right now, the working code uses current JSON setup, where settings.json stores the main paths and timing values, and routes.json maps categories to folders. It currently supports movie, document, show, and fallback. New paths and categories can be simply added by adding/changing the paths in JSON.

In Upcoming versions:
1. Code cleanup and combine or segregate the config files in a cleaner way.
2. Some form of notification.
3. Health Dashboard for monitoring remotely.
