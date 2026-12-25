Privacy
=======

kp-sync runs on your own computer. It has no server, and it sends its author
nothing: no usage data, no reports.

* **Your database** is read and written only in the places that you configure,
  such as a folder in your own cloud storage, a drive, or another computer.
* **Cloud storage** is reached with rclone and the access that you gave it.
  That access is kept on your own devices. You can cancel it at any time in
  your account at the cloud provider.
* **Other connections** are a short check that a configured cloud can be
  reached, the relay if you set one up, and PyPI when you run
  ``kp-sync upgrade``.

The storage provider, PyPI and any computer that you connect to have their own
rules for what they record.

Questions: `open an issue <https://github.com/juando-martin/kp-sync/issues>`_.
