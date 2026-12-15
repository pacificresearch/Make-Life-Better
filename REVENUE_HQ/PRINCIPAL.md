# Principal

This file is a pointer. The principal's profile and the mandate are personal, so they are not in this public
repository.

- Profile: `private/PRINCIPAL.md`
- Mandate: `private/GOAT_MANDATE.md`

`private/` is gitignored. If it is missing (a fresh container), restore the latest backup from the Google Drive
folder "REVENUE_HQ backup (private)":

```
python3 goat.py verify-backup backups/<zip>
python3 goat.py restore backups/<zip> --offsite-ref <drive file id>
```

Do not copy anything from `private/` into a committed file, an issue, a pull request or a commit message.
