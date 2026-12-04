import { useCallback, useEffect, useMemo, useState, useRef } from "react";
import axios from "axios";
import { toast } from "sonner";
import { Camera, CalendarDays, CalendarOff, CheckCircle2, CircleAlert, ClipboardCheck, Clock3, MapPin, RefreshCw, ShieldCheck, User, X } from "lucide-react";
import { API, formatApiError } from "@/lib/api";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";

const MAX_SIZE = 5 * 1024 * 1024;

export default function AttendancePage() {
  const [name, setName] = useState("");
  const [marketing, setMarketing] = useState([]);
  const [attendanceStatus, setAttendanceStatus] = useState(null);
  const [attendanceStatusError, setAttendanceStatusError] = useState("");
  const [photo, setPhoto] = useState(null);
  const [preview, setPreview] = useState(null);
  const [location, setLocation] = useState(null);
  const [cameraActive, setCameraActive] = useState(false);
  const [cameraReady, setCameraReady] = useState(false);
  const [cameraError, setCameraError] = useState("");
  const [validatingPhoto, setValidatingPhoto] = useState(false);
  const [locationStatus, setLocationStatus] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const videoRef = useRef(null);
  const canvasRef = useRef(null);
  const streamRef = useRef(null);
  const attendanceDateRef = useRef(null);

  const getCurrentLocation = (onUpdate) =>
    new Promise((resolve, reject) => {
      if (!navigator.geolocation) {
        reject(new Error("Browser tidak mendukung lokasi GPS"));
        return;
      }
      let bestCoords = null;
      let watchId;
      let settled = false;
      const finish = (callback, value) => {
        if (settled) return;
        settled = true;
        window.clearTimeout(timer);
        if (watchId !== undefined) navigator.geolocation.clearWatch(watchId);
        callback(value);
      };
      const timer = window.setTimeout(() => {
        if (bestCoords && bestCoords.accuracy <= 150) {
          finish(resolve, bestCoords);
          return;
        }
        const accuracy = bestCoords ? ` Akurasi terbaik yang didapat ±${Math.round(bestCoords.accuracy)} m.` : "";
        finish(reject, new Error(`GPS belum cukup presisi setelah 45 detik.${accuracy} Aktifkan Lokasi presisi untuk situs ini, matikan hemat baterai sementara, lalu coba lagi.`));
      }, 45000);
      try {
        watchId = navigator.geolocation.watchPosition(
          ({ coords }) => {
            if (!Number.isFinite(coords.latitude) || !Number.isFinite(coords.longitude) || !Number.isFinite(coords.accuracy)) return;
            if (!bestCoords || coords.accuracy < bestCoords.accuracy) bestCoords = coords;
            onUpdate?.(bestCoords.accuracy);
            if (bestCoords.accuracy <= 150) finish(resolve, bestCoords);
          },
          (error) => {
            if (error.code === 1) {
              finish(reject, new Error("Izin lokasi ditolak. Izinkan lokasi presisi untuk situs ini di pengaturan browser."));
            }
          },
          { enableHighAccuracy: true, timeout: 45000, maximumAge: 0 }
        );
      } catch {
        finish(reject, new Error("Lokasi GPS tidak dapat dimulai. Pastikan izin lokasi browser aktif."));
      }
    });

  const today = new Date();
  const tanggalLabel = attendanceStatus?.date
    ? new Date(`${attendanceStatus.date}T00:00:00`).toLocaleDateString("id-ID", {
      weekday: "long", day: "numeric", month: "long", year: "numeric",
    })
    : today.toLocaleDateString("id-ID", {
    weekday: "long",
    day: "numeric",
    month: "long",
    year: "numeric",
    });
  const normalizedName = name.trim().toLowerCase();
  const matchedMarketing = useMemo(
    () => marketing.find((item) => item.name.toLowerCase() === normalizedName),
    [marketing, normalizedName]
  );
  const filteredMarketing = useMemo(() => {
    if (!normalizedName) return marketing.slice(0, 8);
    return marketing
      .filter((item) => item.name.toLowerCase().includes(normalizedName))
      .slice(0, 8);
  }, [marketing, normalizedName]);
  useEffect(() => {
    if (!preview) return undefined;
    return () => URL.revokeObjectURL(preview);
  }, [preview]);

  const fetchMarketing = async () => {
    try {
      const { data } = await axios.get(`${API}/marketing/available`);
      setMarketing(data);
    } catch {
      toast.error("Daftar marketing belum bisa dimuat");
    }
  };

  const fetchAttendanceStatus = useCallback(async () => {
    try {
      const { data } = await axios.get(`${API}/attendance/status`);
      if (attendanceDateRef.current && attendanceDateRef.current !== data.date) fetchMarketing();
      attendanceDateRef.current = data.date;
      setAttendanceStatus(data);
      setAttendanceStatusError("");
    } catch {
      setAttendanceStatusError("Jadwal absensi belum dapat diperiksa. Coba muat ulang status.");
    }
  }, []);

  useEffect(() => {
    fetchMarketing();
  }, []);

  useEffect(() => {
    fetchAttendanceStatus();
    const interval = window.setInterval(fetchAttendanceStatus, 15000);
    return () => window.clearInterval(interval);
  }, [fetchAttendanceStatus]);

  const stopCamera = useCallback(() => {
    if (streamRef.current) {
      streamRef.current.getTracks().forEach((track) => track.stop());
      streamRef.current = null;
    }
    setCameraActive(false);
    setCameraReady(false);
  }, []);

  useEffect(() => () => stopCamera(), [stopCamera]);

  useEffect(() => {
    if (!cameraActive || !streamRef.current || !videoRef.current) return;
    const video = videoRef.current;
    video.srcObject = streamRef.current;
    video.muted = true;
    video.playsInline = true;
    const playVideo = async () => {
      try {
        await video.play();
      } catch {
        setCameraError("Ketuk area kamera lalu coba lagi jika preview belum muncul.");
      }
    };
    playVideo();
  }, [cameraActive]);

  const getFrontCameraStream = async () => {
    try {
      return await navigator.mediaDevices.getUserMedia({
        audio: false,
        video: {
          facingMode: { exact: "user" },
          width: { ideal: 1280 },
          height: { ideal: 1280 },
        },
      });
    } catch {
      return await navigator.mediaDevices.getUserMedia({
        audio: false,
        video: {
          facingMode: "user",
          width: { ideal: 1280 },
          height: { ideal: 1280 },
        },
      });
    }
  };

  const startCamera = async () => {
    if (!attendanceStatus?.can_submit) {
      toast.error(attendanceStatus?.is_holiday ? "Hari Minggu adalah hari libur." : "Waktu absensi hari ini sudah berakhir.");
      return;
    }
    if (!navigator.mediaDevices?.getUserMedia) {
      setCameraError("Browser ini belum mendukung kamera langsung.");
      return;
    }
    try {
      setCameraError("");
      setPhoto(null);
      setPreview(null);
      setLocation(null);
      stopCamera();
      const stream = await getFrontCameraStream();
      const [track] = stream.getVideoTracks();
      const facingMode = track?.getSettings?.().facingMode;
      if (facingMode && facingMode !== "user") {
        track.stop();
        setCameraError("Wajib memakai kamera depan untuk selfie.");
        return;
      }
      streamRef.current = stream;
      setCameraActive(true);
    } catch {
      setCameraError("Kamera depan wajib diizinkan untuk absensi.");
    }
  };

  const validateCapturedCanvas = async (canvas) => {
    const ctx = canvas.getContext("2d");
    const { data, width, height } = ctx.getImageData(0, 0, canvas.width, canvas.height);
    let brightness = 0;
    let saturatedPixels = 0;

    for (let i = 0; i < data.length; i += 16) {
      const r = data[i];
      const g = data[i + 1];
      const b = data[i + 2];
      const max = Math.max(r, g, b);
      const min = Math.min(r, g, b);
      brightness += (r + g + b) / 3;
      if (max - min > 35) saturatedPixels += 1;
    }

    const sampleCount = data.length / 16;
    const averageBrightness = brightness / sampleCount;
    const saturationRatio = saturatedPixels / sampleCount;

    if (averageBrightness < 72) {
      return "Foto terlalu gelap. Ambil selfie di luar ruangan atau area terbuka yang terang.";
    }
    if (saturationRatio < 0.18) {
      return "Foto terlihat seperti ruangan tertutup/kurang natural. Ambil selfie di luar ruangan yang terang.";
    }

    if ("FaceDetector" in window) {
      try {
        const detector = new window.FaceDetector({ fastMode: true, maxDetectedFaces: 2 });
        const faces = await detector.detect(canvas);
        if (faces.length !== 1) return "Wajib selfie satu wajah. Foto ID card atau objek lain tidak diterima.";
        const face = faces[0].boundingBox;
        const faceArea = (face.width * face.height) / (width * height);
        const faceCenterX = face.x + face.width / 2;
        if (faceArea < 0.08 || faceCenterX < width * 0.22 || faceCenterX > width * 0.78) {
          return "Wajah harus jelas dan berada di tengah kamera depan.";
        }
      } catch {
        return "";
      }
    }

    return "";
  };

  const captureSelfie = async () => {
    if (!videoRef.current || !cameraReady) {
      toast.error("Kamera belum siap");
      return;
    }
    setValidatingPhoto(true);
    try {
      setLocationStatus("Mencari sinyal GPS presisi...");
      const coords = await getCurrentLocation((accuracy) => {
        setLocationStatus(`Mencari GPS presisi... akurasi saat ini ±${Math.round(accuracy)} m`);
      });
      const video = videoRef.current;
      const canvas = canvasRef.current;
      const size = 900;
      canvas.width = size;
      canvas.height = size;
      const ctx = canvas.getContext("2d");
      const sourceSize = Math.min(video.videoWidth, video.videoHeight);
      const sx = (video.videoWidth - sourceSize) / 2;
      const sy = (video.videoHeight - sourceSize) / 2;
      ctx.translate(size, 0);
      ctx.scale(-1, 1);
      ctx.drawImage(video, sx, sy, sourceSize, sourceSize, 0, 0, size, size);
      ctx.setTransform(1, 0, 0, 1, 0, 0);

      const validationError = await validateCapturedCanvas(canvas);
      if (validationError) {
        toast.error(validationError);
        return;
      }

      canvas.toBlob(
        (blob) => {
          if (!blob) {
            toast.error("Foto gagal diambil");
            return;
          }
          if (blob.size > MAX_SIZE) {
            toast.error("Ukuran foto maksimal 5MB");
            return;
          }
          const file = new File([blob], `selfie-${Date.now()}.jpg`, { type: "image/jpeg" });
          setPhoto(file);
          setPreview(URL.createObjectURL(blob));
          setLocation({
            latitude: coords.latitude,
            longitude: coords.longitude,
            accuracy: coords.accuracy,
          });
          stopCamera();
          toast.success("Selfie dan lokasi diterima.");
        },
        "image/jpeg",
        0.86
      );
    } catch (error) {
      toast.error(error?.message || "Selfie gagal diambil. Periksa izin kamera dan lokasi lalu coba lagi.");
    } finally {
      setLocationStatus("");
      setValidatingPhoto(false);
    }
  };

  const retakePhoto = () => {
    setPhoto(null);
    setPreview(null);
    setLocation(null);
    startCamera();
  };

  const handleSubmit = async (e) => {
    e.preventDefault();
    if (!name.trim()) {
      toast.error("Nama lengkap wajib diisi");
      return;
    }
    if (!matchedMarketing) {
      toast.error("Nama marketing tidak terdaftar");
      return;
    }
    if (!photo) {
      toast.error("Foto absensi wajib diunggah");
      return;
    }
    if (!location) {
      toast.error("Lokasi GPS wajib aktif sebelum mengirim absensi");
      return;
    }
    setSubmitting(true);
    try {
      const { data: currentStatus } = await axios.get(`${API}/attendance/status`);
      setAttendanceStatus(currentStatus);
      if (!currentStatus.can_submit) {
        toast.error(currentStatus.is_holiday ? "Hari Minggu adalah hari libur. Absensi tidak dibuka." : "Waktu absensi hari ini berakhir pukul 20.00 WIB.");
        return;
      }
      const formData = new FormData();
      formData.append("name", matchedMarketing.name);
      formData.append("photo", photo);
      formData.append("latitude", String(location.latitude));
      formData.append("longitude", String(location.longitude));
      formData.append("location_accuracy", String(location.accuracy || ""));
      await axios.post(`${API}/attendance`, formData);
      toast.success("Absensi berhasil dikirim. Terima kasih!");
      setName("");
      setPhoto(null);
      setPreview(null);
      setLocation(null);
      fetchMarketing();
      fetchAttendanceStatus();
    } catch (err) {
      toast.error(formatApiError(err));
      if (err?.response?.status === 403) fetchAttendanceStatus();
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="attendance-page min-h-screen px-4 py-6 sm:px-6 sm:py-10 lg:px-8">
      <main className="attendance-main mx-auto flex min-h-[calc(100vh-3rem)] w-full max-w-xl items-start justify-center py-2 sm:items-center" data-testid="attendance-page">
        <section className="w-full">
          <form
            onSubmit={handleSubmit}
            className="attendance-panel mx-auto w-full rounded-lg border bg-white p-5 sm:p-7"
            data-testid="attendance-form"
          >
          <header className="attendance-header mb-5 flex items-center gap-3 border-b border-slate-200 pb-5">
            <div className="attendance-brand-mark" aria-hidden="true">
              <img src="/favicon.png" alt="" />
            </div>
            <div className="min-w-0">
              <p className="text-[11px] font-bold uppercase text-emerald-800">PT Mitra Pulsa Nasional</p>
              <h1 className="mt-1 text-xl font-extrabold text-slate-950 sm:text-2xl">Absensi Marketing</h1>
            </div>
          </header>

          {attendanceStatusError ? (
            <div role="alert" className="attendance-status attendance-status--error mb-5 flex items-center gap-3 rounded-lg px-3 py-2.5 text-sm">
              <CircleAlert className="h-4 w-4 shrink-0" />
              <span className="min-w-0 flex-1">{attendanceStatusError}</span>
              <Button type="button" variant="outline" size="sm" onClick={fetchAttendanceStatus} className="shrink-0">Coba lagi</Button>
            </div>
          ) : attendanceStatus?.is_holiday ? (
            <div role="status" className="attendance-status attendance-status--holiday mb-5 flex items-center gap-2.5 rounded-lg px-3 py-2.5 text-sm">
              <CalendarOff className="h-4 w-4 shrink-0" />
              <span>Minggu adalah hari libur.</span>
            </div>
          ) : attendanceStatus && !attendanceStatus.can_submit ? (
            <div role="status" className="attendance-status attendance-status--closed mb-5 flex items-center gap-2.5 rounded-lg px-3 py-2.5 text-sm">
              <Clock3 className="h-4 w-4 shrink-0" />
              <span>Absensi ditutup pukul 20.00 WIB.</span>
            </div>
          ) : attendanceStatus ? (
            <div role="status" className="attendance-status attendance-status--open mb-5 flex items-center gap-2.5 rounded-lg px-3 py-2.5 text-sm">
              <CheckCircle2 className="h-4 w-4 shrink-0" />
              <span>Absensi tersedia sampai pukul 20.00 WIB.</span>
            </div>
          ) : (
            <p role="status" className="attendance-status attendance-status--loading mb-5 flex items-center gap-2.5 rounded-lg px-3 py-2.5 text-sm">
              <RefreshCw className="h-4 w-4 animate-spin" /> Memeriksa jadwal absensi...
            </p>
          )}

          <div className="space-y-5">
          <div className="space-y-2">
            <Label htmlFor="name" className="flex items-center gap-2 text-sm font-bold text-slate-900">
              <User className="h-4 w-4 text-emerald-700" strokeWidth={1.7} /> Nama Lengkap
            </Label>
            <div className="relative">
              <Input
                id="name"
                data-testid="attendance-name-input"
                placeholder="Cari nama marketing"
                value={name}
                onChange={(e) => setName(e.target.value)}
                autoComplete="off"
                className="h-12 rounded-lg border-slate-200 bg-white px-4 shadow-none focus-visible:ring-2 focus-visible:ring-emerald-500"
              />
              {name && !matchedMarketing && filteredMarketing.length > 0 && (
                <div className="absolute left-0 right-0 top-[calc(100%+0.35rem)] z-20 overflow-hidden rounded-lg border border-slate-200 bg-white shadow-xl shadow-slate-900/10">
                  {filteredMarketing.map((item) => (
                    <button
                      key={item.id}
                      type="button"
                      onClick={() => setName(item.name)}
                      className="block w-full px-4 py-3 text-left text-sm font-semibold text-slate-700 transition hover:bg-emerald-50 hover:text-emerald-700"
                    >
                      {item.name}
                    </button>
                  ))}
                </div>
              )}
            </div>
            {name && (
              <p className={matchedMarketing ? "text-xs font-semibold text-emerald-700" : "text-xs font-semibold text-red-600"}>
                {matchedMarketing ? "Nama marketing ditemukan" : "Nama marketing tidak terdaftar"}
              </p>
            )}
            {!name && marketing.length === 0 && (
              <p className="text-xs font-semibold text-amber-700">
                {attendanceStatus?.is_holiday ? "Hari Minggu libur, tidak ada absensi." : attendanceStatus && !attendanceStatus.can_submit ? "Waktu absensi hari ini sudah berakhir." : "Admin perlu menambahkan nama marketing terlebih dahulu."}
              </p>
            )}
          </div>

          <div className="space-y-2">
            <Label className="flex items-center gap-2 text-sm font-bold text-slate-900">
              <CalendarDays className="h-4 w-4 text-emerald-700" strokeWidth={1.7} /> Hari / Tanggal
            </Label>
            <div
              className="flex h-12 items-center rounded-lg border border-slate-200 bg-slate-50 px-4 text-sm font-medium text-slate-800"
              data-testid="attendance-date-display"
            >
              {tanggalLabel}
            </div>
          </div>

          <div className="space-y-2">
            <Label className="flex items-center gap-2 text-sm font-bold text-slate-900">
              <Camera className="h-4 w-4 text-emerald-700" strokeWidth={1.7} /> Foto Absensi
            </Label>
            <div
              className="attendance-camera-section overflow-hidden rounded-lg border border-slate-200 bg-slate-50"
              data-testid="attendance-camera-section"
            >
              {preview ? (
                <div className="attendance-captured-photo p-3 sm:p-4">
                  <div className="attendance-captured-photo-frame">
                    <img
                      src={preview}
                      alt="Foto selfie absensi yang akan dikirim"
                      className="attendance-photo-preview w-full rounded-lg object-cover"
                      data-testid="attendance-photo-preview"
                    />
                    <div className="attendance-photo-caption" role="status">
                      <CheckCircle2 className="h-5 w-5 shrink-0" />
                      <span>Selfie siap dikirim</span>
                    </div>
                  </div>
                  <Button
                    type="button"
                    variant="outline"
                    onClick={retakePhoto}
                    className="mt-3 h-11 w-full rounded-lg border-slate-200 bg-white font-bold transition hover:border-emerald-700 hover:text-emerald-800"
                    data-testid="attendance-retake-photo-button"
                  >
                    <RefreshCw className="h-4 w-4" strokeWidth={1.7} />
                    Ambil Ulang Selfie
                  </Button>
                </div>
              ) : cameraActive ? (
                <div className="space-y-3 p-3 sm:p-4">
                  <div className="attendance-camera-viewport relative overflow-hidden rounded-lg bg-slate-950">
                    <video
                      ref={videoRef}
                      muted
                      autoPlay
                      playsInline
                      onLoadedMetadata={() => setCameraReady(true)}
                      onCanPlay={() => setCameraReady(true)}
                      className="h-full w-full scale-x-[-1] object-cover"
                      data-testid="attendance-camera-video"
                    />
                    <div className="pointer-events-none absolute inset-[8%] rounded-full border-2 border-white/80 shadow-[0_0_0_999px_rgba(15,23,42,0.16)]" />
                    <span className="absolute left-3 top-3 inline-flex items-center gap-1.5 rounded-full border border-white/20 bg-slate-950/65 px-2.5 py-1 text-xs font-semibold text-white backdrop-blur-sm">
                      <Camera className="h-3.5 w-3.5" /> Kamera depan
                    </span>
                    {!cameraReady && (
                      <div className="absolute inset-0 flex flex-col items-center justify-center gap-2 bg-slate-950/75 text-sm font-semibold text-white" role="status">
                        <RefreshCw className="h-5 w-5 animate-spin" />
                        Mengaktifkan kamera...
                      </div>
                    )}
                  </div>
                  <div className="grid gap-2 sm:grid-cols-2">
                    <Button
                      type="button"
                      onClick={captureSelfie}
                      disabled={!cameraReady || validatingPhoto}
                      className="h-11 rounded-lg bg-emerald-700 font-bold shadow-sm transition duration-200 hover:-translate-y-0.5 hover:bg-emerald-800 active:translate-y-0"
                      data-testid="attendance-capture-selfie-button"
                    >
                      <Camera className="h-4 w-4" strokeWidth={1.7} />
                      {validatingPhoto ? "Memeriksa..." : "Ambil Selfie"}
                    </Button>
                    <Button
                      type="button"
                      variant="outline"
                      onClick={stopCamera}
                      className="h-11 rounded-lg border-slate-200 bg-white font-bold"
                    >
                      <X className="h-4 w-4" strokeWidth={1.7} />
                      Tutup Kamera
                    </Button>
                  </div>
                </div>
              ) : (
                <div className="attendance-camera-empty flex min-h-56 flex-col items-center justify-center gap-4 p-5 text-center">
                  <span className="attendance-camera-icon flex h-14 w-14 items-center justify-center rounded-lg bg-white text-emerald-800">
                    <ShieldCheck className="h-7 w-7" strokeWidth={1.7} />
                  </span>
                  <div>
                    <p className="font-bold text-slate-900">Wajib selfie kamera depan</p>
                  </div>
                  <Button
                    type="button"
                    onClick={startCamera}
                    disabled={!attendanceStatus?.can_submit || Boolean(attendanceStatusError)}
                    className="h-11 rounded-lg bg-emerald-700 font-bold shadow-sm transition duration-200 hover:-translate-y-0.5 hover:bg-emerald-800 active:translate-y-0"
                    data-testid="attendance-start-camera-button"
                  >
                    <Camera className="h-4 w-4" strokeWidth={1.7} />
                    Buka Kamera Depan
                  </Button>
                </div>
              )}
            </div>
            <canvas ref={canvasRef} className="hidden" />
            {cameraError && (
              <p className="text-xs font-semibold text-red-600" data-testid="attendance-camera-error">
                {cameraError}
              </p>
            )}
            {locationStatus && (
              <p className="text-xs font-semibold text-slate-600" role="status" aria-live="polite">
                {locationStatus}
              </p>
            )}
            <p className="attendance-photo-hint text-xs leading-5">
              Selfie kamera depan di area terbuka wajib. Foto ID card, galeri, dan kamera belakang ditolak.
            </p>
            {photo && (
              <p className="text-xs text-slate-500" data-testid="attendance-photo-name">
                {photo.name} - {(photo.size / 1024 / 1024).toFixed(2)} MB
              </p>
            )}
            {location && (
              <div className="flex items-start gap-2 rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-2 text-xs font-semibold leading-5 text-emerald-800">
                <MapPin className="mt-0.5 h-4 w-4 shrink-0" strokeWidth={1.7} />
                <span>
                  Lokasi terkunci: {location.latitude.toFixed(6)}, {location.longitude.toFixed(6)}
                  {location.accuracy ? ` (akurasi ±${Math.round(location.accuracy)} m)` : ""}
                </span>
              </div>
            )}
          </div>

          <Button
            type="submit"
            data-testid="attendance-submit-button"
            disabled={submitting || !matchedMarketing || !attendanceStatus?.can_submit || Boolean(attendanceStatusError)}
          className="h-12 w-full rounded-lg bg-emerald-800 text-base font-bold shadow-md shadow-emerald-950/10 transition duration-200 hover:-translate-y-0.5 hover:bg-emerald-900 active:translate-y-0 disabled:translate-y-0"
          >
            <ClipboardCheck className="mr-1 h-5 w-5" strokeWidth={1.7} />
            {submitting ? "Mengirim..." : attendanceStatus?.is_holiday ? "Libur Minggu" : attendanceStatus && !attendanceStatus.can_submit ? "Absensi Ditutup" : "Kirim Absensi"}
          </Button>
          </div>
          </form>
          <p className="mt-4 text-center">
            <a href="/login" className="text-sm font-semibold text-slate-500 transition-colors hover:text-emerald-800" data-testid="login-link">
              Masuk Admin / Marketing
            </a>
          </p>
        </section>
      </main>
    </div>
  );
}
