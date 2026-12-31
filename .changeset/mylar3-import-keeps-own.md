---
"comicarr": patch
---

An import from Mylar3 no longer changes how you reach and sign in to Comicarr. The login that you just made keeps working, and the port, address, URL root and HTTPS certificate stay as they are here. Before, the Mylar3 login replaced yours, the port moved at the next restart, and a certificate or address that does not exist here stopped Comicarr from starting. If you want the port or certificate of Mylar3, set it in `config.ini`. An API key that worked in Mylar3 still comes along, so apps that use it keep their key.

Imported passwords work right away. The wizard now says when `mylar.db` is damaged, empty or in use, instead of showing 0 series. It finds the database one folder down, as in the linuxserver.io image, and it offers the import again after a stop in the middle.
