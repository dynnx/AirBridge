# Without the app: the Safari page

AirBridge can show the picture as a web page. It needs nothing on the iPad and also works in other current browsers. It has
no touch, keyboard or sound, and more delay than the app.

It is **off** until you turn on *Allow Safari without the app* in *Settings*, because the ordinary page is **not encrypted**.
Somebody in the same network could watch along. Use it only on networks you trust.

1. Turn it on. If Windows Firewall is in the way, AirBridge offers to add a rule; Windows asks for permission once.
2. Scan the QR code with the iPad's camera, or type the address and the code in the browser. Both devices must be on the same network.
3. Tap the picture for *Full screen* and *Lower delay*.

***Lower delay*** opens the same page over https, which is encrypted and lets Safari use its direct video decoder. Safari warns
once, because the certificate was made by your own PC and not by a public authority: *Show Details → visit this website*.

*Share → Add to Home Screen* gives the iPad an icon that opens the page without Safari's bars.

The page uses the TCP ports 47800 and 47801. If another program has them, close it. The firewall rule covers only
AirBridge, only these ports, and only devices in the local network.
