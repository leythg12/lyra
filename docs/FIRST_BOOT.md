# Your LYRA: first start

You need:

* a Raspberry Pi 4 (1 GB or more)
* a microSD card (16 GB or more)
* the official USB-C power supply (5 V / 3 A)
* a speaker on the 3.5 mm jack or a Bluetooth speaker
* a computer with [Raspberry Pi Imager](https://www.raspberrypi.com/software/)

## 1. Flash the card

1. Open Raspberry Pi Imager. Choose **Raspberry Pi 4**, then **Use custom** and select the
   `lyra-os.img.xz` file. If you install LYRA on plain Raspberry Pi OS instead, see
   `deployment/installation/README.md`.
2. Select your microSD card.
3. When Imager offers **OS customisation**, choose **Edit settings**:
   * Hostname: `lyra`
   * Wi-Fi: your network name, password and **country**
   * Username/password: only if you want to log in for maintenance. LYRA itself needs no
     login.
   * Services: enable SSH only if you need it, preferably with a public key.
4. Write the card.

**Wi-Fi without Imager customisation:** after writing, open the card's `bootfs` drive on your
computer. Copy `lyra-wifi.txt.example` to `lyra-wifi.txt` and fill in:

```
ssid=MyHomeNetwork
psk=my wifi password
country=FR
```

LYRA reads this file at boot, saves the network and then **erases the file**. You can also skip
Wi-Fi entirely and plug in an Ethernet cable.

## 2. Boot

Insert the card, connect the speaker and power on. The first boot takes 1-3 minutes (the card
is expanded and the device identity is created). Later boots take under a minute.

LYRA keeps retrying Wi-Fi forever. If your router was off, LYRA connects by itself when the
router comes back.

## 3. Open LYRA

On a phone or computer on the same network, open **http://lyra.local**.

* On Android or older Windows `.local` may not resolve. Use the IP address shown by your router
  (device name `lyra`).
* If you have two LYRAs, the second one becomes `lyra-2.local`.

The page shows:

* the **LYRA ID**, for example `LYRA-7F29A8D4-9C21-4B61`
* a **claim code** like `ABCD-EFGH`, with a **QR code**

Music already on the device plays immediately, even with no internet connection.

## 4. Claim it in LYRA Cloud

1. Scan the QR code, or go to **https://music.leyth.dev/devices/claim** and log in.
2. Enter the claim code. It is valid for 30 minutes, and the page shows a new code when it
   expires.
3. The device appears under **Devices** within about 15 seconds. Your cloud library and
   playlists then download in the background.

## If something is wrong

| Symptom | What to do |
|---|---|
| `lyra.local` doesn't open | Wait 3 minutes after the first boot. Check that the phone is on the same Wi-Fi. Try the IP address. Check the Wi-Fi country (5 GHz networks need it) |
| Wi-Fi never connects | Reflash or recreate `lyra-wifi.txt` (check the password: 8-63 characters). Or use Ethernet and add the network later in the UI or with `sudo lyra wifi "SSID"` |
| No sound from the jack | In the LYRA page, set the output to **Analog** and check the volume |
| Lightning-bolt / under-voltage warning in `lyra diag` | Use the official 5 V / 3 A power supply |
| "Device already registered" in the cloud | The device secret was lost (for example, a reset card). Remove the device in LYRA Web, then claim it again. The LYRA ID stays the same |

For maintenance (with SSH enabled): `lyra status`, `lyra diag`, `lyra logs`. See `docs/OS.md`.
