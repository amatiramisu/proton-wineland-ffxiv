# Proton Wineland FFXIV

Based on [Proton Salkim](https://github.com/nanomatters/proton-salkim).
A custom build to add (DL)-DSR capabilities. Currently only (tested) for the [FFXIV DLSS Forge](https://github.com/amatiramisu/ffxiv-dlss-forge)

It might be usable for other games, if someone knows what they're doing, they probably could do some interesting things with it.
Just don't cheat on your wife with this.

## Install

Release builds target x86-64-v3 CPUs (AVX2). Extract the archive into `~/.local/share/Steam/compatibilitytools.d/`, then select the build in XIVLauncher-RB.

## Use

- Wayland is enabled by default (`PROTON_ENABLE_WAYLAND=1`).
- Set FFXIV to **Borderless Windowed** and pick the DSR/DL-DSR mode and smoothness inside **FFXIV DLSS Forge**.
- **DSR (Gaussian):** linear-light 6x6 separable Gaussian filter (`sRGB -> linear -> filter -> sRGB`) matching NVIDIA driver 621.14, SDR/sRGB swapchains only. Plain SPIR-V compute shader, no external weights required.
- **DL-DSR:** 1.78x and 2.25x only, SDR 8-bit `RGBA8`/`BGRA8` swapchains. Runs NVIDIA 621.14 kernels/weights via `VK_NVX_binary_import`. Targets `sm75`, `sm86` (also used for `sm89`), `sm120` and `sm121` (tested on RTX 5070 Ti / `sm120`).

## Environment variables

- `WINE_DSR_FACTORS`: comma-separated area factors (default: NVIDIA's `1.20` to `4.00`; `0` disables).
- `WINE_DSR_SMOOTHNESS`: `0` to `100` smoothness in percent (when not overridden live by Forge).
- `WINE_DLDSR_PATH`: path to extracted `621.14` DL-DSR assets (auto-detected from `files/share/dldsr/621.14` when present).
- `WAYLANDDRV_PRIMARY_MONITOR`: explicit primary monitor override (otherwise follows KDE Plasma or GNOME).

## Patches on top of Proton Salkim

- `patches/wine/0001`: DSR and DL-DSR desktop modes above native resolution, downsampled by the Vulkan swapchain, with live control API for Forge.
- `patches/wine/0002`: dynamic base relocation for `.exe` files so Dalamud hooks have room (from GE-Proton).
- `patches/wine/0003`: re-request fullscreen during pending Wayland configures when switching DSR modes in borderless windowed.
- `patches/wine/0004` + `desktop_monitor.py`: KDE Plasma (`kde_output_order_v1`) and GNOME (Mutter D-Bus) primary monitor detection without Steam.

## Build

Source builds do not include DL-DSR assets. Provide your own kernels and weights from NVIDIA's Windows driver 621.14.

Extract `Display.Driver/nvlddmkm.sys` from the [621.14 driver installer](https://us.download.nvidia.com/Windows/621.14/621.14-desktop-win10-win11-64bit-international-dch-whql.exe), then run the extractor from the repository root:

```sh
mkdir -p dldsr-assets
python3 tools/extract-dldsr.py /path/to/nvlddmkm.sys dldsr-assets/621.14
```

The extractor needs Python 3 and the matching driver file. The output directory must be new, with an existing parent directory.

```sh
mkdir build && cd build
CFLAGS="-O3 -march=x86-64-v3 -mtune=core-avx2" ../configure.sh --enable-ccache --build-name=<name>
make redist
```

`make redist` includes the complete `dldsr-assets/621.14` directory when it exists. Use `make redist DLDSR_ASSETS=/absolute/path/to/assets` to package another directory, or `make redist DLDSR_ASSETS=` to omit the assets.
