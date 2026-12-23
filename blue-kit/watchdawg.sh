#!/bin/sh
printf "▗▖ ▗▖ ▗▄▖▗▄▄▄▖▗▄▄▖▗▖ ▗▖▗▄▄▄  ▗▄▖ ▗▖ ▗▖ ▗▄▄▖\n";
printf "▐▌ ▐▌▐▌ ▐▌ █ ▐▌   ▐▌ ▐▌▐▌  █▐▌ ▐▌▐▌ ▐▌▐▌   \n";
printf "▐▌ ▐▌▐▛▀▜▌ █ ▐▌   ▐▛▀▜▌▐▌  █▐▛▀▜▌▐▌ ▐▌▐▌▝▜▌\n";
printf "▐▙█▟▌▐▌ ▐▌ █ ▝▚▄▄▖▐▌ ▐▌▐▙▄▄▀▐▌ ▐▌▐▙█▟▌▝▚▄▞▘\n";
printf "                           Version 1.1.1   \n\n";

if [ "$1" != "" ] && [ "$2" != "" ]; then
   BACKUP_DIR="${1%/}"
   INPUT=$2
else
   printf "no arguments. \ninput backup directory and input file"
   exit
fi


mkdir -p "$BACKUP_DIR"
echo "Backup dir created"
LOG_DIR="/var/log/.wd/"
mkdir -p "$LOG_DIR"
touch "$LOG_DIR/wd.log"
chattr +a /var/log/.wd/


# directory entries get recursively expanded into a separate watchlist file (kept alongside $INPUT), never back into $INPUT itself — appending to it while reading permanently grew the sources file on every restart
WATCHLIST="$(dirname "$INPUT")/watchlist"
: > "$WATCHLIST"

while IFS= read -r line; do
   if [ -d "$line" ]; then
      find "$line" -type f >> "$WATCHLIST"
   elif [ -f "$line" ]; then
      printf "adding file to watchlist: %s\n" "$line"
      echo "$line" >> "$WATCHLIST"
      cp -p --parents "$line" "$BACKUP_DIR"
   else
      printf "file or folder %s doesn't exist\n" "$line"
   fi
done < "$INPUT"

while IFS= read -r line; do
   [ -f "$line" ] || continue
   [ -f "$BACKUP_DIR$line" ] || cp -p --parents "$line" "$BACKUP_DIR"
done < "$WATCHLIST"


while true; do
   while IFS= read -r line; do
      [ -f "$line" ] || continue
      diff -q "$line" "$BACKUP_DIR$line" >/dev/null 2>&1
      DIFF_EXIT_CODE=$?


      if [ "$DIFF_EXIT_CODE" -eq 1 ]; then
         echo "============" >> "$LOG_DIR/wd.log"
         echo "Woof! File change detected on file $line"
         echo "CHANGE on file $line at $(date)" >> "$LOG_DIR/wd.log"
         diff "$line" "$BACKUP_DIR$line" 2>&1 | head -n 200 >> "$LOG_DIR/wd.log"
         mkdir -p "$(dirname "$BACKUP_DIR$line")"
         cp -p "$line" "$BACKUP_DIR$line"
      fi
   done < "$WATCHLIST"

   sleep 3
done


