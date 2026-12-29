import React, { useState, useRef, useEffect } from 'react';
import { BrowserRouter as Router, Routes, Route, Navigate, useNavigate } from 'react-router-dom';
import { TranscriptionResult } from './types';
import { FileUpload } from './components/FileUpload';
import { LiveRecorder } from './components/LiveRecorder';
import { InterviewCoding } from './components/InterviewCoding';
import { TranscriptionCard } from './components/TranscriptionCard';
import { transcribeAudio } from './services/transcriptionService';
import { syncToBackend } from './services/storageService';
import { LoginPage } from './components/LoginPage';
import { AdminConsole } from './components/AdminConsole';
import { UserProfile } from './components/UserProfile';
import { api } from './services/api';
import { TRANSCRIPTION_API_URL } from './services/config';
import {
  clearAuthStorage,
  getAccessToken,
  getStoredUser
} from './services/authStorage';

// Set to true to show the Interview Analysis (PRISM) tab
const SHOW_PRISM_TAB = false;

// Assets
import logo1 from './assets/icons/ammachilabs-logo.png';
import logo2 from './assets/icons/amrita-logo.png';
import logo3 from './assets/icons/cwege_logo_black.png';

const Dashboard: React.FC = () => {
  const [showProfile, setShowProfile] = useState(false);
  const [result, setResult] = useState<TranscriptionResult | null>(null);
  const [audioUrl, setAudioUrl] = useState<string | undefined>();
  const [originalFile, setOriginalFile] = useState<File | undefined>();
  const [isProcessing, setIsProcessing] = useState(false);
  const [status, setStatus] = useState('');
  const [progress, setProgress] = useState(0);
  const [fileDuration, setFileDuration] = useState<string>('');
  const [fileDurationSeconds, setFileDurationSeconds] = useState<number>(0);
  const [elapsedSeconds, setElapsedSeconds] = useState(0);
  const [processingTimeTaken, setProcessingTimeTaken] = useState<number | null>(null);
  const [activeTab, setActiveTab] = useState<'upload' | 'record' | 'prism'>('upload');
  const [isDark, setIsDark] = useState(() => {
    if (typeof window !== 'undefined') {
      return localStorage.getItem('viveka-theme') === 'dark' ||
        (!localStorage.getItem('viveka-theme') && window.matchMedia('(prefers-color-scheme: dark)').matches);
    }
    return false;
  });

  useEffect(() => {
    if (isDark) {
      document.documentElement.classList.add('dark');
      localStorage.setItem('viveka-theme', 'dark');
    } else {
      document.documentElement.classList.remove('dark');
      localStorage.setItem('viveka-theme', 'light');
    }
  }, [isDark]);
  const sessionRef = useRef(0);
  const activeRequestRef = useRef<AbortController | null>(null);
  const timerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const startTimeRef = useRef<number>(0);
  // Track (elapsedSeconds, progress) pairs so ETA uses real measured rate
  const progressHistoryRef = useRef<Array<{elapsed: number; progress: number}>>([]);

  useEffect(() => {
    if (isProcessing) {
      setElapsedSeconds(0);
      startTimeRef.current = Date.now();
      progressHistoryRef.current = [];
      timerRef.current = setInterval(() => setElapsedSeconds(s => s + 1), 1000);
    } else {
      if (timerRef.current) { clearInterval(timerRef.current); timerRef.current = null; }
    }
    return () => { if (timerRef.current) { clearInterval(timerRef.current); timerRef.current = null; } };
  }, [isProcessing]);
  const restartSession = () => {sessionRef.current += 1;

  activeRequestRef.current?.abort();
  activeRequestRef.current = null;

  setResult(null);
  setOriginalFile(undefined);
  setAudioUrl(undefined);

  setIsProcessing(false);
  setProgress(0);
  setStatus('');
  setFileDuration('');
  setFileDurationSeconds(0);
  setElapsedSeconds(0);
  setProcessingTimeTaken(null);
  progressHistoryRef.current = [];
  setActiveTab('upload');
};
  const navigate = useNavigate();
  const currentUser = getStoredUser();
  const transcriptionBackendUrl = TRANSCRIPTION_API_URL;
  const backendPipelineConfigured = Boolean(transcriptionBackendUrl);

  
  const handleAudioSource = async (file: File) => {
    const currentSession = sessionRef.current;   // ⭐ important
    setIsProcessing(true);
    setOriginalFile(file);
    setStatus('Initializing Verbatim Protocol...');
    setProgress(0);
    
    const audio = new Audio();
    audio.src = URL.createObjectURL(file);
    audio.onloadedmetadata = () => {
      const minutes = Math.floor(audio.duration / 60);
      const seconds = Math.floor(audio.duration % 60);
      setFileDuration(`${minutes}:${seconds.toString().padStart(2, '0')}`);
      setFileDurationSeconds(Math.round(audio.duration));
    };
    
    setAudioUrl(audio.src);
    const requestController = new AbortController();
    activeRequestRef.current = requestController;

    try {
      const transcription = await transcribeAudio(
        file, 
        file.type || "audio/mpeg", 
        (msg, prog) => {
          setStatus(msg);
          if (prog !== undefined) {
            setProgress(current => {
              const next = Math.max(current, prog);
              if (next !== current) {
                const elapsed = Math.round((Date.now() - startTimeRef.current) / 1000);
                progressHistoryRef.current.push({ elapsed, progress: next });
                // Keep only last 6 data points for the rolling rate estimate
                if (progressHistoryRef.current.length > 6) progressHistoryRef.current.shift();
              }
              return next;
            });
          }
        },
        (partialResult) => {
          if (currentSession !== sessionRef.current) return;
          setResult(partialResult);
        },
        requestController.signal
      );
      
      // ⭐ if user restarted → ignore this result
      if (currentSession !== sessionRef.current) return;
      setResult(transcription);
      setProcessingTimeTaken(Math.round((Date.now() - startTimeRef.current) / 1000));
      await syncToBackend(file, transcription);

    } catch (error: any) {
      if (error?.name === 'AbortError' || currentSession !== sessionRef.current) {
        return;
      }
      console.error(error);
      alert(`Viveka Protocol Error: ${error.message || "Analysis failed."}`);
    } finally {
      if (currentSession !== sessionRef.current) return;
      activeRequestRef.current = null;
      setIsProcessing(false);
      setProgress(100);
    }
  };

  return (
    <div className="min-h-screen bg-[#fbfcfd] dark:bg-slate-950 text-slate-900 dark:text-slate-100 font-sans flex flex-col transition-colors duration-300">
      {/* HEADER: Responsive stacking for Mobile */}
      <header className="w-full max-w-[95rem] mx-auto px-4 md:px-8 py-4 md:py-6 flex flex-col md:flex-row justify-between items-center gap-6 shrink-0">
        <div className="text-center md:text-left">
          <h1 className="text-3xl md:text-4xl font-black tracking-tight text-[#1e293b] dark:text-white">Viveka AI</h1>
          <p className="text-[#64748b] dark:text-slate-400 font-bold tracking-[0.15em] text-[10px] md:text-[11px] uppercase">Qualitative Verbatim Specialist</p>
        </div>
        
        <div className="flex flex-col items-center gap-6 md:flex-row md:gap-12">
          <div className="flex items-center gap-4 md:gap-8 justify-center">
            <img src={logo2} alt="Amrita" className="h-10 md:h-16 w-auto object-contain" />
            <img src={logo3} alt="CWEGE" className="h-9 md:h-14 w-auto object-contain" />
            <img src={logo1} alt="Ammachi Labs" className="h-6 md:h-9 w-auto object-contain" />
          </div>
          <div className="flex flex-wrap justify-center gap-2 md:gap-3">
            {currentUser.isAdmin && (
              <button onClick={() => navigate('/admin')} className="px-4 md:px-6 py-2 md:py-3 bg-violet-600 text-white rounded-xl text-[10px] md:text-[11px] font-black uppercase tracking-widest shadow-lg hover:shadow-violet-200 transition-all">
                Switch to Admin
              </button>
            )}
            <button onClick={() => setShowProfile(true)} className="px-4 md:px-6 py-2 md:py-3 bg-white dark:bg-slate-800 border border-slate-200 dark:border-slate-700 text-slate-600 dark:text-slate-300 rounded-xl text-[10px] md:text-[11px] font-black uppercase tracking-widest shadow-sm hover:border-violet-400 transition-all">
              My Profile
            </button>

            {/* Dark mode toggle */}
            <button
              onClick={() => setIsDark(d => !d)}
              title={isDark ? 'Switch to light mode' : 'Switch to dark mode'}
              className="px-3 py-2 md:py-3 bg-white dark:bg-slate-800 border border-slate-200 dark:border-slate-700 text-slate-600 dark:text-slate-300 rounded-xl shadow-sm hover:border-violet-400 transition-all flex items-center gap-1.5"
            >
              {isDark ? (
                <svg className="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                  <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M12 3v1m0 16v1m9-9h-1M4 12H3m15.364-6.364l-.707.707M6.343 17.657l-.707.707M17.657 17.657l-.707-.707M6.343 6.343l-.707-.707M12 8a4 4 0 100 8 4 4 0 000-8z" />
                </svg>
              ) : (
                <svg className="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                  <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M20.354 15.354A9 9 0 018.646 3.646 9.003 9.003 0 0012 21a9.003 9.003 0 008.354-5.646z" />
                </svg>
              )}
              <span className="text-[10px] font-black uppercase tracking-widest hidden md:inline">
                {isDark ? 'Light' : 'Dark'}
              </span>
            </button>

            <button 
              onClick={() => {
                api.logout();
                clearAuthStorage();
                navigate('/login');
              }}
              className="px-4 md:px-6 py-2 md:py-3 bg-white dark:bg-slate-800 border border-slate-200 dark:border-slate-700 text-slate-600 dark:text-slate-300 rounded-xl text-[10px] md:text-[11px] font-black uppercase tracking-widest hover:text-rose-600 shadow-sm transition-all"
            >
              Logout
            </button>
          </div>
        </div>
      </header>

      {/* MAIN CONTAINER */}
      <main className="w-full max-w-6xl mx-auto px-4 md:px-6 flex flex-col pb-8 md:pb-12">
        {!result ? (
          <div className="flex flex-col gap-6 md:gap-8">
            {/* WELCOME HEADER */}
            <div className="text-center">
              <h2 className="text-2xl md:text-4xl font-extrabold text-[#0f172a] dark:text-white mb-2">Welcome to Viveka AI 👋</h2>
              <p className="text-slate-500 dark:text-slate-400 max-w-2xl mx-auto text-sm md:text-base">
                High-Fidelity Qualitative Research. Viveka helps you process recordings into transcription, 
                transliteration, translation, and basic analysis — automatically.
              </p>
            </div>

            <div className="bg-white dark:bg-slate-900 rounded-2xl border border-slate-100 dark:border-slate-800 shadow-sm p-4 md:p-5">
              <div className="flex flex-col md:flex-row md:items-center gap-3 md:gap-4">
                <div className="flex-1">
                  <p className="font-bold text-slate-900 dark:text-white text-xs md:text-sm mb-1">Backend Transcription Pipeline</p>
                  <p className="text-slate-500 dark:text-slate-400 text-[11px] md:text-xs">Deepgram handles server-side transcription. Gemini generates translation and summary after chunk merge.</p>
                </div>
                <div className={`px-4 py-3 rounded-xl text-[10px] md:text-[11px] font-black uppercase tracking-widest shadow-sm ${backendPipelineConfigured ? 'bg-emerald-50 text-emerald-700 border border-emerald-200' : 'bg-amber-50 text-amber-700 border border-amber-200'}`}>
                  {backendPipelineConfigured ? 'Pipeline Ready' : 'Pipeline Not Configured'}
                </div>
              </div>
            </div>

            {/* BEST PRACTICES CARDS: Stacks on Mobile */}
            <div className="grid grid-cols-1 md:grid-cols-3 gap-4 md:gap-6">
              <div className="bg-white dark:bg-slate-800 p-4 md:p-5 rounded-2xl border border-slate-100 dark:border-slate-700 flex items-start gap-4 shadow-sm">
                <div className="w-10 h-10 md:w-12 md:h-12 bg-slate-50 dark:bg-slate-700 rounded-xl flex items-center justify-center shrink-0 border border-slate-100 dark:border-slate-600 text-lg md:text-xl">⚖️</div>
                <div>
                  <p className="font-bold text-slate-900 dark:text-white text-xs md:text-sm mb-1">File Limit:</p>
                  <p className="text-slate-500 dark:text-slate-400 text-[11px] md:text-xs leading-relaxed">Large uploads are accepted through chunked transfer. Backend is designed for long-form chunked processing.</p>
                </div>
              </div>

              <div className="bg-white dark:bg-slate-800 p-4 md:p-5 rounded-2xl border border-slate-100 dark:border-slate-700 flex items-start gap-4 shadow-sm">
                <div className="w-10 h-10 md:w-12 md:h-12 bg-slate-50 dark:bg-slate-700 rounded-xl flex items-center justify-center shrink-0 border border-slate-100 dark:border-slate-600 text-lg md:text-xl">✂️</div>
                <div>
                  <p className="font-bold text-slate-900 dark:text-white text-xs md:text-sm mb-1">For Speed:</p>
                  <p className="text-slate-500 dark:text-slate-400 text-[11px] md:text-xs leading-relaxed">The backend normalizes audio, creates 10-minute chunks, and processes them in parallel.</p>
                </div>
              </div>

              <div className="bg-white dark:bg-slate-800 p-4 md:p-5 rounded-2xl border border-slate-100 dark:border-slate-700 flex items-start gap-4 shadow-sm">
                <div className="w-10 h-10 md:w-12 md:h-12 bg-slate-50 dark:bg-slate-700 rounded-xl flex items-center justify-center shrink-0 border border-slate-100 dark:border-slate-600 text-lg md:text-xl">⏸️</div>
                <div>
                  <p className="font-bold text-slate-900 dark:text-white text-xs md:text-sm mb-1">Recording Tip:</p>
                  <p className="text-slate-500 dark:text-slate-400 text-[11px] md:text-xs leading-relaxed">Live recordings still work, and longer source files now process directly through the backend transcription pipeline without relying on the Redis worker queue.</p>
                </div>
              </div>
            </div>

            {/* METHOD SELECTION: Stacks on Mobile */}
            <div className={`grid grid-cols-1 ${SHOW_PRISM_TAB ? 'md:grid-cols-3' : 'md:grid-cols-2'} gap-4 md:gap-6`}>
              <div 
                onClick={() => setActiveTab('upload')}
                className={`cursor-pointer p-5 md:p-6 rounded-[1.5rem] md:rounded-[2rem] border-2 transition-all flex items-center gap-4 md:gap-6 ${activeTab === 'upload' ? 'border-violet-500 bg-white dark:bg-slate-800 shadow-xl md:scale-[1.02]' : 'border-transparent bg-slate-50/50 dark:bg-slate-800/50 hover:bg-white dark:hover:bg-slate-800'}`}
              >
                <div className="w-12 h-12 md:w-14 md:h-14 bg-[#0f172a] rounded-xl md:rounded-2xl flex items-center justify-center text-white shrink-0 shadow-lg">
                  <svg className="w-6 h-6 md:w-8 md:h-8" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth="2" d="M9 13h6m-3-3v6m5 5H7a2 2 0 01-2-2V5a2 2 0 012-2h5.586a1 1 0 01.707.293l5.414 5.414a1 1 0 01.293.707V19a2 2 0 01-2 2z" /></svg>
                </div>
                <div>
                  <h4 className="text-lg md:text-xl font-bold text-slate-900 dark:text-white leading-tight">File Upload</h4>
                  <p className="text-slate-400 dark:text-slate-500 text-xs md:text-sm mt-1">Submit audio → auto-analyze</p>
                </div>
              </div>

              <div 
                onClick={() => setActiveTab('record')}
                className={`cursor-pointer p-5 md:p-6 rounded-[1.5rem] md:rounded-[2rem] border-2 transition-all flex items-center gap-4 md:gap-6 ${activeTab === 'record' ? 'border-violet-500 bg-white dark:bg-slate-800 shadow-xl md:scale-[1.02]' : 'border-transparent bg-slate-50/50 dark:bg-slate-800/50 hover:bg-white dark:hover:bg-slate-800'}`}
              >
                <div className="w-12 h-12 md:w-14 md:h-14 bg-violet-600 rounded-xl md:rounded-2xl flex items-center justify-center text-white shrink-0 shadow-lg">
                  <svg className="w-6 h-6 md:w-8 md:h-8" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth="2" d="M19 11a7 7 0 01-7 7m0 0a7 7 0 01-7-7m7 7v4m0 0H8m4 0h4m-4-8a3 3 0 01-3-3V5a3 3 0 116 0v6a3 3 0 01-3 3z" /></svg>
                </div>
                <div>
                  <h4 className="text-lg md:text-xl font-bold text-slate-900 dark:text-white leading-tight">Live Recording</h4>
                  <p className="text-slate-400 dark:text-slate-500 text-xs md:text-sm mt-1">Record in the Live Studio</p>
                </div>
              </div>

              {SHOW_PRISM_TAB && (
              <div 
                onClick={() => setActiveTab('prism')}
                className={`cursor-pointer p-5 md:p-6 rounded-[1.5rem] md:rounded-[2rem] border-2 transition-all flex items-center gap-4 md:gap-6 ${activeTab === 'prism' ? 'border-violet-500 bg-white dark:bg-slate-800 shadow-xl md:scale-[1.02]' : 'border-transparent bg-slate-50/50 dark:bg-slate-800/50 hover:bg-white dark:hover:bg-slate-800'}`}
              >
                <div className="w-12 h-12 md:w-14 md:h-14 bg-gradient-to-br from-violet-500 to-fuchsia-600 rounded-xl md:rounded-2xl flex items-center justify-center text-white shrink-0 shadow-lg">
                  <svg className="w-6 h-6 md:w-7 md:h-7" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth="2" d="M9 5H7a2 2 0 00-2 2v12a2 2 0 002 2h10a2 2 0 002-2V7a2 2 0 00-2-2h-2M9 5a2 2 0 002 2h2a2 2 0 002-2M9 5a2 2 0 012-2h2a2 2 0 012 2m-6 9l2 2 4-4" /></svg>
                </div>
                <div>
                  <h4 className="text-lg md:text-xl font-bold text-slate-900 dark:text-white leading-tight">Interview Analysis</h4>
                  <p className="text-slate-400 dark:text-slate-500 text-xs md:text-sm mt-1">PRISM coding of transcripts</p>
                </div>
              </div>
              )}
            </div>

            {/* BELOW BOX: Responsive minimum height */}
            <div className="min-h-[400px] md:min-h-[550px] bg-white dark:bg-slate-900 rounded-[2rem] md:rounded-[3rem] border border-slate-100 dark:border-slate-800 shadow-2xl shadow-slate-200/50 dark:shadow-none flex flex-col items-center justify-center overflow-hidden">
                {SHOW_PRISM_TAB && activeTab === 'prism' ? (
                  <InterviewCoding />
                ) : isProcessing ? (
  <div className="w-full max-w-lg text-center p-6 md:p-12 animate-fade-in bg-white/50 dark:bg-slate-900/50 rounded-3xl">

    {originalFile && (
      <div className="flex items-center justify-center gap-2 mb-5">
        <svg className="w-4 h-4 text-violet-400 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
          <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M9 19V6l12-3v13M9 19c0 1.105-1.343 2-3 2s-3-.895-3-2 1.343-2 3-2 3 .895 3 2zm12-3c0 1.105-1.343 2-3 2s-3-.895-3-2 1.343-2 3-2 3 .895 3 2z" />
        </svg>
        <span className="text-xs font-black uppercase tracking-widest text-violet-500 truncate max-w-[280px]" title={originalFile.name}>
          {originalFile.name}
        </span>
        {fileDuration && (
          <span className="text-xs text-slate-400 font-mono">· {fileDuration}</span>
        )}
      </div>
    )}

    <h2 className="text-lg md:text-xl font-black uppercase text-[#1e293b] dark:text-white mb-5 tracking-tighter leading-tight">
      {status}
    </h2>

    <div className="w-full h-3 bg-slate-100 dark:bg-slate-800 rounded-full overflow-hidden border border-slate-200 dark:border-slate-700 mb-3 shadow-inner">
      <div
        className="h-full bg-violet-600 rounded-full transition-all duration-700"
        style={{ width: `${Math.max(2, progress)}%` }}
      />
    </div>

    {/* Stage labels under progress bar */}
    <div className="flex justify-between text-[9px] font-black uppercase tracking-widest text-slate-300 dark:text-slate-600 mb-5 px-0.5">
      <span className={progress >= 5  ? 'text-violet-400' : ''}>Upload</span>
      <span className={progress >= 35 ? 'text-violet-400' : ''}>Transcribe</span>
      <span className={progress >= 75 ? 'text-violet-400' : ''}>Merge</span>
      <span className={progress >= 95 ? 'text-violet-400' : ''}>Done</span>
    </div>

    {/* Elapsed + ETA row */}
    {(() => {
      const fmt = (s: number) => `${String(Math.floor(s / 60)).padStart(2,'0')}:${String(s % 60).padStart(2,'0')}`;

      // Compute ETA from rolling progress rate
      // Use last two recorded data points to get current velocity
      const history = progressHistoryRef.current;
      let etaSec: number | null = null;
      if (progress >= 5 && progress < 98 && history.length >= 2) {
        const oldest = history[0];
        const newest = history[history.length - 1];
        const deltaP = newest.progress - oldest.progress;
        const deltaT = newest.elapsed - oldest.elapsed;
        if (deltaP > 0 && deltaT > 0) {
          const rate = deltaP / deltaT; // progress points per second
          const remaining = 100 - newest.progress;
          const rawEta = remaining / rate;
          // Clamp ETA: at least 5s, at most 30 min
          etaSec = Math.max(5, Math.min(1800, Math.round(rawEta)));
        }
      }

      return (
        <div className="flex items-center justify-center gap-4 mb-5">
          <div className="flex items-center gap-2">
            <span className="w-1.5 h-1.5 bg-violet-500 rounded-full animate-pulse shrink-0"></span>
            <span className="text-slate-500 dark:text-slate-400 text-sm font-bold font-mono">{fmt(elapsedSeconds)}</span>
            <span className="text-slate-300 dark:text-slate-600 text-xs">elapsed</span>
          </div>
          <span className="text-slate-200 dark:text-slate-700">|</span>
          <div className="text-xs font-bold font-mono">
            {etaSec !== null ? (
              <span className="text-violet-500">~{fmt(etaSec)} remaining</span>
            ) : (
              <span className="text-slate-400">{progress}%</span>
            )}
          </div>
        </div>
      );
    })()}

    <p className="text-slate-400 dark:text-slate-500 text-xs italic font-semibold mb-8">
      {progress < 25 ? 'Uploading audio file...'
        : progress < 70 ? 'Transcribing audio in parallel chunks...'
        : progress < 85 ? 'Merging chunk transcripts...'
        : 'Generating summary & translation...'}
    </p>

    <button
      onClick={restartSession}
      className="px-8 py-3 rounded-xl border border-rose-300 dark:border-rose-800 text-rose-600 dark:text-rose-400 font-bold hover:bg-rose-50 dark:hover:bg-rose-900/20 transition"
    >
      Cancel & Restart
    </button>

  </div>
) : (
  <div className="w-full h-full flex items-center justify-center p-4 md:p-10">
<div className="flex flex-col items-center gap-6">
  {activeTab === 'upload' ? (
    <FileUpload onFileSelect={(file) => { if (file) handleAudioSource(file); }} isProcessing={isProcessing} />
  ) : (
    <LiveRecorder onRecordingComplete={handleAudioSource} isProcessing={isProcessing} />
  )}

  {/* ⭐ Restart visible once file/recording exists */}
  {(originalFile || audioUrl) && (
    <button
      onClick={restartSession}
      className="px-8 py-3 rounded-xl border border-rose-300 dark:border-rose-800 text-rose-600 dark:text-rose-400 font-bold hover:bg-rose-50 dark:hover:bg-rose-900/20 transition"
    >
      Restart
    </button>
  )}
</div>
                  </div>
                )}
            </div>
          </div>
        ) : (
          <div className="py-2 md:py-4">
            <TranscriptionCard result={result} audioUrl={audioUrl} originalFileName={originalFile?.name} originalFile={originalFile} onRestart={restartSession} processingTimeTaken={processingTimeTaken} />
          </div>
        )}
      </main>

      {/* FOOTER */}
      <footer className="mt-auto py-4 md:py-6 text-center text-slate-400 dark:text-slate-600 text-[10px] md:text-[11px] font-black uppercase tracking-widest border-t border-slate-100 dark:border-slate-800 bg-white dark:bg-slate-950 px-4">
        Version 2.0 | High-Fidelity Qualitative Research Protocol
      </footer>

      {/* Profile overlay — renders over the app without unmounting it */}
      {showProfile && (
        <div className="fixed inset-0 z-50 overflow-y-auto">
          <div className="absolute inset-0 bg-black/40 dark:bg-black/60 backdrop-blur-sm" onClick={() => setShowProfile(false)} />
          <div className="relative min-h-screen">
            {/* eslint-disable-next-line @typescript-eslint/no-explicit-any */}
            {React.createElement(UserProfile as any, { onClose: () => setShowProfile(false) })}
          </div>
        </div>
      )}
    </div>
  );
};

const ProtectedRoute = ({ children }: { children: React.ReactElement }) => {
  const isAuthenticated = !!getAccessToken();
    return isAuthenticated ? children : <Navigate to="/login" replace />;
};

const AdminRoute = ({ children }: { children: React.ReactElement }) => {
  const isAuthenticated = !!getAccessToken();
  const user = getStoredUser();
  return isAuthenticated && user.isAdmin ? children : <Navigate to="/" replace />;
};

const App: React.FC = () => {
    return (
        <Router>
            <Routes>
                <Route path="/login" element={<LoginPage />} />
                <Route path="/admin" element={<AdminRoute><AdminConsole /></AdminRoute>} />
                <Route path="/profile/:userId" element={<ProtectedRoute><UserProfile /></ProtectedRoute>} />
                <Route path="/my-profile" element={<ProtectedRoute><UserProfile /></ProtectedRoute>} />
                <Route path="/" element={<ProtectedRoute><Dashboard /></ProtectedRoute>} />
            </Routes>
        </Router>
    );
};

export default App;


// import React, { useState, useEffect, useRef } from 'react';
// import { BrowserRouter as Router, Routes, Route, Navigate, useNavigate } from 'react-router-dom';
// import { TranscriptionResult } from './types';
// import { FileUpload } from './components/FileUpload';
// import { LiveRecorder } from './components/LiveRecorder';
// import { TranscriptionCard } from './components/TranscriptionCard';
// import { transcribeAudio } from './services/geminiService';
// import { syncToBackend } from './services/storageService';
// import { LoginPage } from './components/LoginPage';
// import { AdminConsole } from './components/AdminConsole';
// import { UserProfile } from './components/UserProfile';
// import { api } from './services/api';

// // Assets
// import logo1 from './assets/icons/ammachilabs-logo.png';
// import logo2 from './assets/icons/amrita-logo.png';
// import logo3 from './assets/icons/cwege_logo_black.png';

// const Dashboard: React.FC = () => {
//   const [result, setResult] = useState<TranscriptionResult | null>(null);
//   const [audioUrl, setAudioUrl] = useState<string | undefined>();
//   const [originalFile, setOriginalFile] = useState<File | undefined>();
//   const [isProcessing, setIsProcessing] = useState(false);
//   const [status, setStatus] = useState('');
//   const [progress, setProgress] = useState(0);
//   const [fileDuration, setFileDuration] = useState<string>('');
//   const [activeTab, setActiveTab] = useState<'upload' | 'record'>('upload');
  
//   const progressTimerRef = useRef<number | null>(null);
//   const navigate = useNavigate();
//   const currentUser = JSON.parse(localStorage.getItem('viveka_user') || '{}');

//   useEffect(() => {
//     if (isProcessing) {
//       progressTimerRef.current = window.setInterval(() => {
//         setProgress(prev => {
//           if (prev < 20) return prev + 0.8; 
//           if (prev < 40) return prev + 0.3;
//           if (prev < 80) return prev + 0.1;
//           if (prev < 98) return prev + 0.02;
//           return prev;
//         });
//       }, 500);
//     } else {
//       if (progressTimerRef.current) clearInterval(progressTimerRef.current);
//     }
//     return () => { if (progressTimerRef.current) clearInterval(progressTimerRef.current); };
//   }, [isProcessing]);

//   const handleAudioSource = async (file: File) => {
//     setIsProcessing(true);
//     setOriginalFile(file);
//     setStatus('Initializing Verbatim Protocol...');
//     setProgress(0);
    
//     const audio = new Audio();
//     audio.src = URL.createObjectURL(file);
//     audio.onloadedmetadata = () => {
//       const minutes = Math.floor(audio.duration / 60);
//       const seconds = Math.floor(audio.duration % 60);
//       setFileDuration(`${minutes}:${seconds.toString().padStart(2, '0')}`);
//     };
    
//     setAudioUrl(audio.src);

//     try {
//       const transcription = await transcribeAudio(
//         file, 
//         file.type || "audio/mpeg", 
//         (msg, prog) => {
//           setStatus(msg);
//           if (prog !== undefined) {
//             setProgress(current => Math.max(current, prog));
//           }
//         }
//       );
      
//       setResult(transcription);
//       await syncToBackend(file, transcription);
//     } catch (error: any) {
//       console.error(error);
//       alert(`Viveka Protocol Error: ${error.message || "Analysis failed."}`);
//     } finally {
//       setIsProcessing(false);
//       setProgress(100);
//     }
//   };

//   const handleReset = () => {
//     setResult(null);
//     setAudioUrl(undefined);
//     setOriginalFile(undefined);
//     setProgress(0);
//     setStatus('');
//     setFileDuration('');
//   };

//   return (
//     // Changed: Removed overflow-hidden to allow natural scrolling
//     <div className="min-h-screen bg-[#fbfcfd] text-slate-900 font-sans flex flex-col">
//       {/* HEADER: Keeping Large Amrita branding */}
//       <header className="w-full max-w-[95rem] mx-auto px-8 py-6 flex justify-between items-center shrink-0">
//         <div className="text-left">
//           <h1 className="text-4xl font-black tracking-tight text-[#1e293b]">Viveka AI</h1>
//           <p className="text-[#64748b] font-bold tracking-[0.15em] text-[11px] uppercase">Qualitative Verbatim Specialist</p>
//         </div>
        
//         <div className="flex items-center gap-12">
//           <div className="flex items-center gap-8">
//             <img src={logo2} alt="Amrita" className="h-16 w-auto object-contain" />
//             <img src={logo3} alt="CWEGE" className="h-14 w-auto object-contain" />
//             <img src={logo1} alt="Ammachi Labs" className="h-9 w-auto object-contain" />
//           </div>
//           <div className="flex gap-3">
//             {currentUser.isAdmin && (
//               <button onClick={() => navigate('/admin')} className="px-6 py-3 bg-violet-600 text-white rounded-xl text-[11px] font-black uppercase tracking-widest shadow-lg hover:shadow-violet-200 transition-all">
//                 Switch to Admin
//               </button>
//             )}
//             <button onClick={() => navigate('/my-profile')} className="px-6 py-3 bg-white border border-slate-200 text-slate-600 rounded-xl text-[11px] font-black uppercase tracking-widest shadow-sm hover:border-violet-400">
//               My Profile
//             </button>
//             <button 
//               onClick={() => {
//                 api.logout();
//                 localStorage.removeItem('viveka_user');
//                 localStorage.removeItem('access_token');
//                 navigate('/login');
//               }}
//               className="px-6 py-3 bg-white border border-slate-200 text-slate-600 rounded-xl text-[11px] font-black uppercase tracking-widest hover:text-rose-600 shadow-sm"
//             >
//               Logout
//             </button>
//           </div>
//         </div>
//       </header>

//       {/* MAIN CONTAINER */}
//       <main className="w-full max-w-6xl mx-auto px-6 flex flex-col pb-12">
//         {!result ? (
//           <div className="flex flex-col gap-8">
//             {/* WELCOME HEADER */}
//             <div className="text-center">
//               <h2 className="text-4xl font-extrabold text-[#0f172a] mb-2">Welcome to Viveka AI 👋</h2>
//               <p className="text-slate-500 max-w-2xl mx-auto text-base">
//                 High-Fidelity Qualitative Research. Viveka helps you process recordings into transcription, 
//                 transliteration, translation, and basic analysis — automatically.
//               </p>
//             </div>

//             {/* BEST PRACTICES CARDS: Top Position */}
//             <div className="grid grid-cols-3 gap-6">
//               <div className="bg-white p-5 rounded-2xl border border-slate-100 flex items-start gap-4 shadow-sm hover:shadow-md transition-shadow">
//                 <div className="w-12 h-12 bg-slate-50 rounded-xl flex items-center justify-center shrink-0 border border-slate-100 text-xl">⚖️</div>
//                 <div>
//                   <p className="font-bold text-slate-900 text-sm mb-1">File Limit:</p>
//                   <p className="text-slate-500 text-xs leading-relaxed">Max audio size: 100 MB</p>
//                 </div>
//               </div>

//               <div className="bg-white p-5 rounded-2xl border border-slate-100 flex items-start gap-4 shadow-sm hover:shadow-md transition-shadow">
//                 <div className="w-12 h-12 bg-slate-50 rounded-xl flex items-center justify-center shrink-0 border border-slate-100 text-xl">✂️</div>
//                 <div>
//                   <p className="font-bold text-slate-900 text-sm mb-1">For Speed:</p>
//                   <p className="text-slate-500 text-xs leading-relaxed">Split long audio into 20-30 MB parts (smaller files finish faster)</p>
//                 </div>
//               </div>

//               <div className="bg-white p-5 rounded-2xl border border-slate-100 flex items-start gap-4 shadow-sm hover:shadow-md transition-shadow">
//                 <div className="w-12 h-12 bg-slate-50 rounded-xl flex items-center justify-center shrink-0 border border-slate-100 text-xl">⏸️</div>
//                 <div>
//                   <p className="font-bold text-slate-900 text-sm mb-1">Live Recording Tip:</p>
//                   <p className="text-slate-500 text-xs leading-relaxed">Keep recordings short and stop at natural breaks. Record multiple parts for long sessions.</p>
//                 </div>
//               </div>
//             </div>

//             {/* METHOD SELECTION */}
//             <div className="grid grid-cols-2 gap-6">
//               <div 
//                 onClick={() => setActiveTab('upload')}
//                 className={`cursor-pointer p-6 rounded-[2rem] border-2 transition-all flex items-center gap-6 ${activeTab === 'upload' ? 'border-violet-500 bg-white shadow-xl scale-[1.02]' : 'border-transparent bg-slate-50/50 hover:bg-white hover:shadow-lg'}`}
//               >
//                 <div className="w-16 h-16 bg-[#0f172a] rounded-2xl flex items-center justify-center text-white shrink-0 shadow-lg">
//                   <svg className="w-8 h-8" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth="2" d="M9 13h6m-3-3v6m5 5H7a2 2 0 01-2-2V5a2 2 0 012-2h5.586a1 1 0 01.707.293l5.414 5.414a1 1 0 01.293.707V19a2 2 0 01-2 2z" /></svg>
//                 </div>
//                 <div>
//                   <h4 className="text-2xl font-bold text-slate-900 leading-tight">File Upload</h4>
//                   <p className="text-slate-400 text-sm mt-1">Submit audio → results appear automatically</p>
//                 </div>
//               </div>

//               <div 
//                 onClick={() => setActiveTab('record')}
//                 className={`cursor-pointer p-6 rounded-[2rem] border-2 transition-all flex items-center gap-6 ${activeTab === 'record' ? 'border-violet-500 bg-white shadow-xl scale-[1.02]' : 'border-transparent bg-slate-50/50 hover:bg-white hover:shadow-lg'}`}
//               >
//                 <div className="w-16 h-16 bg-violet-600 rounded-2xl flex items-center justify-center text-white shrink-0 shadow-lg">
//                   <svg className="w-8 h-8" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth="2" d="M19 11a7 7 0 01-7 7m0 0a7 7 0 01-7-7m7 7v4m0 0H8m4 0h4m-4-8a3 3 0 01-3-3V5a3 3 0 116 0v6a3 3 0 01-3 3z" /></svg>
//                 </div>
//                 <div>
//                   <h4 className="text-2xl font-bold text-slate-900 leading-tight">Live Recording</h4>
//                   <p className="text-slate-400 text-sm mt-1">Record directly in the Live Studio</p>
//                 </div>
//               </div>
//             </div>

//             {/* BELOW BOX: INCREASED SIZE & PROFESSIONALLY ALIGNED */}
//             <div className="min-h-[550px] bg-white rounded-[3rem] border border-slate-100 shadow-2xl shadow-slate-200/50 flex flex-col items-center justify-center overflow-hidden">
//                 {isProcessing ? (
//                   <div className="w-full max-w-lg text-center p-12 animate-fade-in">
//                     <h2 className="text-3xl font-black uppercase text-[#1e293b] mb-8 tracking-tighter">{status}</h2>
//                     <div className="w-full h-6 bg-slate-50 rounded-full overflow-hidden border-2 border-slate-100 p-1.5 mb-6 shadow-inner">
//                       <div className="h-full bg-violet-600 rounded-full transition-all duration-300 shadow-[0_0_15px_rgba(124,58,237,0.4)]" style={{ width: `${progress}%` }} />
//                     </div>
//                     <p className="text-slate-400 text-sm italic font-semibold">Viveka AI is processing your verbatim data...</p>
//                   </div>
//                 ) : (
//                   <div className="w-full h-full flex items-center justify-center p-10">
//                       <div className="w-full flex justify-center scale-110">
//                           {activeTab === 'upload' ? (
//                             <FileUpload onFileSelect={handleAudioSource} isProcessing={isProcessing} />
//                           ) : (
//                             <LiveRecorder onRecordingComplete={handleAudioSource} isProcessing={isProcessing} />
//                           )}
//                       </div>
//                   </div>
//                 )}
//             </div>
//           </div>
//         ) : (
//           <div className="py-4">
//             <TranscriptionCard result={result} audioUrl={audioUrl} originalFileName={originalFile?.name} originalFile={originalFile} />
//           </div>
//         )}
//       </main>

//       {/* FOOTER */}
//       <footer className="mt-auto py-6 text-center text-slate-400 text-[11px] font-black uppercase tracking-widest border-t border-slate-100 bg-white">
//         Version 2.0 | High-Fidelity Qualitative Research Protocol
//       </footer>
//     </div>
//   );
// };

// // ... Routing logic remains the same ...
// const ProtectedRoute = ({ children }: { children: React.ReactElement }) => {
//     const isAuthenticated = !!localStorage.getItem('access_token');
//     return isAuthenticated ? children : <Navigate to="/login" replace />;
// };

// const App: React.FC = () => {
//     return (
//         <Router>
//             <Routes>
//                 <Route path="/login" element={<LoginPage />} />
//                 <Route path="/admin" element={<ProtectedRoute><AdminConsole /></ProtectedRoute>} />
//                 <Route path="/profile/:userId" element={<ProtectedRoute><UserProfile /></ProtectedRoute>} />
//                 <Route path="/my-profile" element={<ProtectedRoute><UserProfile /></ProtectedRoute>} />
//                 <Route path="/" element={<ProtectedRoute><Dashboard /></ProtectedRoute>} />
//             </Routes>
//         </Router>
//     );
// };

// export default App;