# CRITICAL: Set environment variables BEFORE any TensorFlow/MediaPipe imports
import os
os.environ["TF_ENABLE_ONEDNN_OPTS"] = "0"
os.environ["OMP_NUM_THREADS"] = "1"
os.environ["TF_NUM_INTEROP_THREADS"] = "1"
os.environ["TF_NUM_INTRAOP_THREADS"] = "1"
os.environ["TF_CPP_MIN_LOG_LEVEL"] = "2"  # Suppress TF warnings

from flask import Flask, render_template, Response, request, jsonify, session, redirect, url_for
import cv2
import threading
import time
import sys
import traceback
import logging
import uuid
import numpy as np

# Set up logging
logging.basicConfig(level=logging.DEBUG, 
                   format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
                   handlers=[logging.StreamHandler()])
logger = logging.getLogger(__name__)

# Import attempt with error handling
try:
    from pose_estimation.estimation import PoseEstimator
    # NEW: Import Exercise Engine
    from exercises.engine import ExerciseEngine
    from exercises.loader import get_available_exercises, get_exercise_info
    from utils.draw_text_with_background import draw_text_with_background
    logger.info("Successfully imported pose estimation modules")
except ImportError as e:
    logger.error(f"Failed to import required modules: {e}")
    traceback.print_exc()
    sys.exit(1)

# Try to import WorkoutLogger with fallback
try:
    from db.workout_logger import WorkoutLogger
    workout_logger = WorkoutLogger()
    logger.info("Successfully initialized workout logger")
except ImportError:
    logger.warning("WorkoutLogger import failed, creating dummy class")
    
    class DummyWorkoutLogger:
        def __init__(self):
            pass
        def log_workout(self, *args, **kwargs):
            return {}
        def get_recent_workouts(self, *args, **kwargs):
            return []
        def get_weekly_stats(self, *args, **kwargs):
            return {}
        def get_exercise_distribution(self, *args, **kwargs):
            return {}
        def get_user_stats(self, *args, **kwargs):
            return {'total_workouts': 0, 'total_exercises': 0, 'streak_days': 0}
    
    workout_logger = DummyWorkoutLogger()

logger.info("Setting up Flask application")
app = Flask(__name__)
app.secret_key = 'fitness_trainer_secret_key'  # Required for sessions

# Global variables
camera = None
camera_lock = threading.RLock()
camera_stream_generation = 0
camera_enabled = False
output_frame = None
lock = threading.Lock()
exercise_running = False
exercise_engine = ExerciseEngine()  # NEW: Global exercise engine
current_exercise_type = None
exercise_goal = 0
sets_completed = 0
sets_goal = 0
workout_start_time = None
workout_report = None
workout_completed_reps = 0
workout_form_scores = []

# FPS tracking
fps_counter = 0
fps_start_time = time.time()
current_fps = 0

# Video analysis storage
UPLOAD_FOLDER = 'uploads'
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
video_analyses = {}  # Store ongoing video analyses

# Video upload limits
MAX_VIDEO_SIZE_MB = 50  # Max 50MB video
MAX_VIDEO_DURATION_SEC = 120  # Max 2 minutes


def finalize_workout():
    """Freeze the final live workout totals before another exercise reset."""
    global workout_report

    exercise = exercise_engine.exercise
    score = (
        round(sum(workout_form_scores) / len(workout_form_scores))
        if workout_form_scores
        else (exercise.current_form_score if exercise else 0)
    )
    workout_report = {
        'exercise': get_exercise_info(current_exercise_type).get(
            'name', (current_exercise_type or 'Workout').replace('_', ' ').title()
        ),
        'exercise_type': current_exercise_type,
        'sets_completed': sets_completed,
        'sets_goal': sets_goal,
        'reps_completed': workout_completed_reps,
        'reps_per_set': exercise_goal,
        'form_score': score,
        'grade': exercise.get_form_score_grade(score) if exercise else 'N/A',
        'duration_seconds': max(0, int(time.time() - workout_start_time))
        if workout_start_time else 0,
        'completed': sets_completed >= sets_goal,
    }
    workout_logger.log_workout(
        exercise_type=current_exercise_type,
        sets=workout_report['sets_completed'],
        reps=workout_report['reps_completed'],
        duration_seconds=workout_report['duration_seconds']
    )
    return workout_report

def initialize_camera():
    global camera
    with camera_lock:
        if camera is None:
            try:
                print("[INFO] Attempting to initialize camera...")
                capture = cv2.VideoCapture(0, cv2.CAP_DSHOW)
                if not capture.isOpened():
                    capture.release()
                    raise RuntimeError("Camera could not be opened. Please check your device.")
                capture.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
                capture.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
                capture.set(cv2.CAP_PROP_FPS, 30)
                camera = capture
                print("[INFO] Camera initialized successfully.")
            except Exception as e:
                logger.error("Failed to initialize camera: %s", e)
                camera = None
        return camera


def release_camera():
    global camera
    with camera_lock:
        if camera is not None:
            camera.release()
            camera = None


# Global pose estimator - ONLY ONE instance, created lazily when needed
_pose_estimator = None
_pose_estimator_lock = threading.Lock()

def get_pose_estimator():
    """Get or create the single PoseEstimator instance"""
    global _pose_estimator
    with _pose_estimator_lock:
        if _pose_estimator is None:
            _pose_estimator = PoseEstimator()
        return _pose_estimator

def generate_frames():
    global output_frame, lock, exercise_running, exercise_engine
    global exercise_goal, sets_completed, sets_goal
    global fps_counter, fps_start_time, current_fps, camera_stream_generation, camera_enabled
    global workout_completed_reps, workout_form_scores

    pose_estimator = None
    with camera_lock:
        if not camera_enabled:
            return
        camera_stream_generation += 1
        stream_generation = camera_stream_generation
        if not initialize_camera():
            logger.error("Camera initialization failed. Exiting frame generation.")
            return

    try:
        while True:
            with camera_lock:
                if stream_generation != camera_stream_generation or camera is None:
                    break
                success, frame = camera.read()

            if not success:
                logger.warning("Unable to read frame from camera.")
                break

            fps_counter += 1
            elapsed = time.time() - fps_start_time
            if elapsed >= 1.0:
                current_fps = fps_counter / elapsed
                fps_counter = 0
                fps_start_time = time.time()

            if exercise_running and exercise_engine.exercise:
                if pose_estimator is None:
                    pose_estimator = get_pose_estimator()

                results = pose_estimator.estimate_pose(frame, exercise_engine.exercise_name)
                if results.pose_landmarks:
                    result = exercise_engine.process_frame(frame, results.pose_landmarks.landmark)
                    if result["success"]:
                        exercise_engine.draw_status_overlay(frame, exercise_goal, sets_goal, sets_completed)
                        exercise_engine.draw_form_score(frame)

                        if exercise_engine.get_counter() >= exercise_goal:
                            workout_completed_reps += exercise_engine.get_counter()
                            workout_form_scores.extend(
                                exercise_engine.exercise.rep_form_scores
                            )
                            sets_completed += 1
                            if sets_completed >= sets_goal:
                                exercise_running = False
                                report = finalize_workout()
                                avg_score = report['form_score']
                                draw_text_with_background(
                                    frame, f"WORKOUT COMPLETE! Avg Score: {avg_score}",
                                    (frame.shape[1] // 2 - 200, frame.shape[0] // 2),
                                    cv2.FONT_HERSHEY_DUPLEX, 1.0, (255, 255, 255), (0, 200, 0), 2
                                )
                            else:
                                exercise_engine.reset()
                                draw_text_with_background(
                                    frame, f"SET {sets_completed} COMPLETE! Rest for 30 sec",
                                    (frame.shape[1] // 2 - 200, frame.shape[0] // 2),
                                    cv2.FONT_HERSHEY_DUPLEX, 1.0, (255, 255, 255), (0, 0, 200), 2
                                )
            else:
                cv2.putText(frame, "Select an exercise to begin",
                            (frame.shape[1] // 2 - 180, frame.shape[0] // 2),
                            cv2.FONT_HERSHEY_DUPLEX, 0.8, (255, 255, 255), 1)
                exercises = get_available_exercises()
                cv2.putText(frame, f"Available: {len(exercises)} exercises",
                            (frame.shape[1] // 2 - 120, frame.shape[0] // 2 + 40),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.6, (200, 200, 200), 1)

            cv2.putText(frame, f"FPS: {current_fps:.1f}", (frame.shape[1] - 100, 30),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 0), 1)

            with lock:
                output_frame = frame.copy()

            ret, buffer = cv2.imencode('.jpg', output_frame)
            if not ret:
                logger.warning("Failed to encode camera frame.")
                continue
            yield (b'--frame\r\n'
                   b'Content-Type: image/jpeg\r\n\r\n' + buffer.tobytes() + b'\r\n')
    finally:
        with camera_lock:
            if stream_generation == camera_stream_generation:
                camera_enabled = False
                release_camera()

@app.route('/')
def index():
    """Home page with exercise selection"""
    logger.info("Rendering index page")
    try:
        return render_template('index.html')
    except Exception as e:
        logger.error(f"Error rendering index: {e}")
        return f"Error rendering template: {str(e)}", 500

@app.route('/dashboard')
def dashboard():
    """Dashboard page with workout statistics"""
    logger.info("Rendering dashboard page")
    try:
        # Get data for the dashboard
        recent_workouts = workout_logger.get_recent_workouts(5)
        weekly_stats = workout_logger.get_weekly_stats()
        exercise_distribution = workout_logger.get_exercise_distribution()
        user_stats = workout_logger.get_user_stats()
        
        # Format workouts for display
        formatted_workouts = []
        for workout in recent_workouts:
            formatted_workouts.append({
                'date': workout['date'],
                'exercise': workout['exercise_type'].replace('_', ' ').title(),
                'sets': workout['sets'],
                'reps': workout['reps'],
                'duration': f"{workout['duration_seconds'] // 60}:{workout['duration_seconds'] % 60:02d}"
            })
        
        # Calculate total workouts this week
        weekly_workout_count = sum(day['workout_count'] for day in weekly_stats.values())
        
        return render_template('dashboard.html',
                              recent_workouts=formatted_workouts,
                              weekly_workouts=weekly_workout_count,
                              total_workouts=user_stats['total_workouts'],
                              total_exercises=user_stats['total_exercises'],
                              streak_days=user_stats['streak_days'])
    except Exception as e:
        logger.error(f"Error in dashboard: {e}")
        traceback.print_exc()
        return f"Error loading dashboard: {str(e)}", 500

@app.route('/video_feed')
def video_feed():
    """Video streaming route"""
    return Response(generate_frames(),
                   mimetype='multipart/x-mixed-replace; boundary=frame')

@app.route('/start_camera', methods=['POST'])
def start_camera():
    """Allow the camera stream only after an explicit live-camera action."""
    global camera_enabled
    with camera_lock:
        camera_enabled = True
    return jsonify({'success': True})

@app.route('/stop_camera', methods=['POST'])
def stop_camera():
    """Stop and release camera"""
    global exercise_running, camera_stream_generation, camera_enabled
    exercise_running = False
    with camera_lock:
        camera_enabled = False
        camera_stream_generation += 1
        release_camera()
    logger.info("Camera stopped and released")
    return jsonify({'success': True})

@app.route('/start_exercise', methods=['POST'])
def start_exercise():
    """Start a new exercise based on user selection"""
    global exercise_running, exercise_engine, current_exercise_type
    global exercise_goal, sets_completed, sets_goal
    global workout_start_time, workout_report
    global workout_completed_reps, workout_form_scores
    
    data = request.json
    exercise_type = data.get('exercise_type')
    sets_goal = int(data.get('sets', 3))
    exercise_goal = int(data.get('reps', 10))
    
    # Reset counters
    sets_completed = 0
    workout_start_time = time.time()
    workout_report = None
    workout_completed_reps = 0
    workout_form_scores = []
    
    # NEW: Use Exercise Engine to load exercise from YAML
    available = get_available_exercises()
    if exercise_type not in available:
        return jsonify({'success': False, 'error': f'Invalid exercise type. Available: {available}'})
    
    # Load exercise
    if not exercise_engine.set_exercise(exercise_type):
        return jsonify({'success': False, 'error': f'Failed to load exercise: {exercise_type}'})
    
    current_exercise_type = exercise_type
    
    # Start the exercise
    exercise_running = True
    
    logger.info(f"Started exercise: {exercise_type}, goal: {exercise_goal} reps x {sets_goal} sets")
    
    return jsonify({
        'success': True,
        'exercise': exercise_type,
        'info': get_exercise_info(exercise_type)
    })

@app.route('/stop_exercise', methods=['POST'])
def stop_exercise():
    """Stop the current exercise and log the workout"""
    global exercise_running, exercise_engine, current_exercise_type
    global workout_start_time, sets_completed, exercise_goal, sets_goal
    global workout_completed_reps, workout_form_scores
    
    if exercise_running and exercise_engine.exercise:
        current_counter = exercise_engine.get_counter()
        workout_completed_reps += current_counter
        workout_form_scores.extend(exercise_engine.exercise.rep_form_scores)
        if exercise_goal > 0 and current_counter >= exercise_goal:
            sets_completed += 1
        report = finalize_workout()

        logger.info("Workout stopped. Avg form score: %s", report['form_score'])
    
    exercise_running = False
    return jsonify({'success': True, 'report': workout_report})

@app.route('/get_status', methods=['GET'])
def get_status():
    """Return current exercise status"""
    global exercise_engine, sets_completed, exercise_goal, sets_goal, exercise_running
    
    status = {
        'exercise_running': exercise_running,
        'current_reps': exercise_engine.get_counter() if exercise_engine.exercise else 0,
        'current_set': sets_completed + 1 if exercise_running else 0,
        'total_sets': sets_goal,
        'rep_goal': exercise_goal,
        'workout_report': workout_report
    }
    
    # Add form score if exercise is running
    if exercise_running and exercise_engine.exercise:
        ex_status = exercise_engine.get_status()
        status['form_score'] = ex_status.get('form_score', 100)
        status['avg_form_score'] = ex_status.get('avg_form_score', 100)
        status['form_grade'] = ex_status.get('form_grade', 'A')
    
    return jsonify(status)

@app.route('/exercises', methods=['GET'])
def list_exercises():
    """Return list of all available exercises"""
    exercises = get_available_exercises()
    exercises_info = {ex: get_exercise_info(ex) for ex in exercises}
    return jsonify({
        'exercises': exercises,
        'info': exercises_info,
        'count': len(exercises)
    })

@app.route('/profile')
def profile():
    """User profile page"""
    # Default user data (would come from database in production)
    user = {
        'name': '',
        'initials': 'FT',
        'title': 'Amateur Athlete',
        'joined': 'January 2026',
        'age': None,
        'gender': None,
        'height': None,
        'weight': None
    }
    
    # Calculate stats from workout logger
    stats = {
        'total_workouts': 0,
        'total_reps': 0,
        'total_minutes': 0,
        'streak': 0,
        'weekly_workouts': 0,
        'today_reps': 0,
        'avg_form_score': 85
    }
    
    # Try to get stats from workout logger
    try:
        workout_stats = workout_logger.get_dashboard_stats()
        stats['total_workouts'] = workout_stats.get('total_workouts', 0)
        stats['streak'] = workout_stats.get('streak_days', 0)
        stats['weekly_workouts'] = workout_stats.get('weekly_workouts', 0)
        
        # Get total reps from recent workouts
        recent = workout_logger.get_recent_workouts(100)
        stats['total_reps'] = sum(w.get('reps', 0) for w in recent)
        stats['total_minutes'] = sum(w.get('duration', 0) for w in recent)
    except Exception as e:
        logger.warning(f"Could not load workout stats: {e}")
    
    # Get favorite exercises
    favorites = []
    try:
        exercise_stats = workout_logger.get_exercise_stats()
        favorites = [
            {'name': ex['exercise'].replace('_', ' ').title(), 'count': ex['count']}
            for ex in exercise_stats[:5]
        ]
    except Exception as e:
        logger.warning(f"Could not load favorites: {e}")
    
    # Settings defaults
    settings = {
        'notifications': True,
        'dark_mode': False,
        'sounds': True,
        'units': 'metric'
    }
    
    # Calculate progress percentages for goals
    stats['weekly_progress'] = min(100, int((stats['weekly_workouts'] / 5) * 100))
    stats['reps_progress'] = min(100, int((stats['today_reps'] / 50) * 100))
    stats['form_progress'] = min(100, stats['avg_form_score'])
    
    return render_template('profile.html', 
                          user=user, 
                          stats=stats, 
                          favorites=favorites,
                          settings=settings)

@app.route('/api/profile/update', methods=['POST'])
def update_profile():
    """Update user profile - API endpoint"""
    try:
        data = request.get_json()
        # In a real app, this would save to a database
        # For now, we just acknowledge the update
        return jsonify({'success': True, 'message': 'Profile updated'})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})

# ============================================
# VIDEO ANALYSIS ROUTES
# ============================================

@app.route('/video_analysis')
def video_analysis():
    """Video analysis page"""
    return render_template('video_analysis.html')

@app.route('/api/video/upload', methods=['POST'])
def upload_video():
    """Upload video for analysis"""
    if 'video' not in request.files:
        return jsonify({'success': False, 'error': 'No video file provided'})
    
    video_file = request.files['video']
    exercise_type = request.form.get('exercise_type')
    
    if not exercise_type:
        return jsonify({'success': False, 'error': 'No exercise type specified'})
    
    if video_file.filename == '':
        return jsonify({'success': False, 'error': 'No file selected'})
    
    # Check file size (in memory before saving)
    video_file.seek(0, 2)  # Seek to end
    file_size = video_file.tell()
    video_file.seek(0)  # Seek back to start
    
    max_size_bytes = MAX_VIDEO_SIZE_MB * 1024 * 1024
    if file_size > max_size_bytes:
        return jsonify({
            'success': False, 
            'error': f'Video çok büyük! Max {MAX_VIDEO_SIZE_MB}MB, yüklenen: {file_size / (1024*1024):.1f}MB'
        })
    
    # Generate unique ID
    video_id = str(uuid.uuid4())
    
    # Save video
    filename = f"{video_id}_{video_file.filename}"
    filepath = os.path.join(UPLOAD_FOLDER, filename)
    video_file.save(filepath)
    
    # Check video duration
    cap = cv2.VideoCapture(filepath)
    if cap.isOpened():
        fps = cap.get(cv2.CAP_PROP_FPS) or 30
        frame_count = cap.get(cv2.CAP_PROP_FRAME_COUNT)
        duration = frame_count / fps
        cap.release()
        
        if duration > MAX_VIDEO_DURATION_SEC:
            os.remove(filepath)  # Delete the uploaded file
            return jsonify({
                'success': False,
                'error': f'Video çok uzun! Max {MAX_VIDEO_DURATION_SEC} saniye, yüklenen: {duration:.0f} saniye'
            })
    
    # Initialize analysis state
    video_analyses[video_id] = {
        'status': 'processing',
        'progress': 0,
        'filepath': filepath,
        'exercise_type': exercise_type,
        'reps': 0,
        'form_score': 100,
        'avg_form_score': 100,
        'grade': 'A',
        'state': 'READY',
        'feedback': '',
        'engine': ExerciseEngine(),
        'total_frames': 0,
        'processed_frames': 0
    }
    
    # Load exercise into engine (not used in subprocess mode, but keep for status)
    video_analyses[video_id]['engine'].set_exercise(exercise_type)
    
    # Start background processing using subprocess
    thread = threading.Thread(target=process_video_subprocess, args=(video_id,))
    thread.daemon = True
    thread.start()
    
    return jsonify({
        'success': True,
        'video_id': video_id,
        'message': 'Video uploaded, processing started'
    })

def process_video_subprocess(video_id):
    """Process video in a separate subprocess to avoid memory issues"""
    import subprocess
    import json
    from collections import deque
    
    logger.info(f"Starting video processing (subprocess) for {video_id}")
    
    analysis = video_analyses.get(video_id)
    if not analysis:
        logger.error(f"Analysis not found for {video_id}")
        return
    
    analysis['status'] = 'processing'
    
    # Output paths
    output_json_path = os.path.join(UPLOAD_FOLDER, f"{video_id}_results.json")
    output_video_path = os.path.join(UPLOAD_FOLDER, f"{video_id}_processed.mp4")
    
    try:
        # Run video processor in subprocess WITH output video
        cmd = [
            sys.executable,  # Use same Python interpreter
            'video_processor.py',
            analysis['filepath'],
            analysis['exercise_type'],
            output_json_path,
            output_video_path  # NEW: Output video with skeleton overlay
        ]
        
        logger.info(f"Running subprocess: {' '.join(cmd)}")
        
        # Start subprocess - capture output for debugging
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,  # Combine stderr with stdout
            cwd=os.path.dirname(os.path.abspath(__file__)),
            text=True,
            bufsize=1
        )
        
        output_lines = deque(maxlen=50)

        def capture_output():
            if process.stdout is None:
                return
            for line in process.stdout:
                line = line.rstrip()
                output_lines.append(line)
                logger.info("[Subprocess] %s", line)

        output_thread = threading.Thread(target=capture_output, daemon=True)
        output_thread.start()

        # Poll status independently from subprocess output so stats stay live.
        while process.poll() is None:
            if os.path.exists(output_json_path):
                try:
                    with open(output_json_path, 'r') as f:
                        results = json.load(f)
                    analysis['progress'] = results.get('progress', 0)
                    analysis['reps'] = results.get('reps', 0)
                    analysis['form_score'] = results.get('form_score', 100)
                    analysis['avg_form_score'] = results.get('avg_form_score', 100)
                    analysis['grade'] = results.get('grade', 'A')
                    analysis['state'] = results.get('state', 'UNKNOWN')
                    analysis['feedback'] = results.get('feedback', '')
                except (OSError, json.JSONDecodeError) as e:
                    logger.debug("Analysis status is not ready to read yet: %s", e)
            time.sleep(0.25)
        
        process.wait()
        output_thread.join(timeout=2)
        
        if process.returncode == 0 and os.path.exists(output_json_path):
            with open(output_json_path, 'r') as f:
                results = json.load(f)
            
            analysis['status'] = results.get('status', 'completed')
            analysis['progress'] = 100
            analysis['reps'] = results.get('reps', 0)
            analysis['form_score'] = results.get('form_score', 100)
            analysis['avg_form_score'] = results.get('avg_form_score', 100)
            analysis['grade'] = results.get('grade', 'A')
            analysis['state'] = results.get('state', 'COMPLETED')
            analysis['feedback'] = results.get('feedback', '')
            
            # Get actual output video path from results (extension may have changed)
            actual_output_video = results.get('output_video', output_video_path)
            if actual_output_video and os.path.exists(actual_output_video):
                analysis['processed_video'] = actual_output_video
            elif os.path.exists(output_video_path):
                analysis['processed_video'] = output_video_path
            else:
                # Try .avi extension as fallback
                avi_path = output_video_path.rsplit('.', 1)[0] + '.avi'
                if os.path.exists(avi_path):
                    analysis['processed_video'] = avi_path
                else:
                    analysis['processed_video'] = None
            
            if results.get('error'):
                analysis['status'] = 'error'
                analysis['error'] = results['error']
            
            logger.info(f"Video processing completed: {analysis['reps']} reps, output: {output_video_path}")
        else:
            analysis['status'] = 'error'
            error_output = "\n".join(output_lines) or "No subprocess output was captured"
            analysis['error'] = f"Subprocess failed: {error_output}"
            logger.error(f"Subprocess error: {analysis['error']}")
        
        # Cleanup JSON file (keep processed video for download)
        try:
            if os.path.exists(output_json_path):
                os.remove(output_json_path)
            # Delete original video (keep processed one)
            if os.path.exists(analysis['filepath']):
                os.remove(analysis['filepath'])
        except Exception as e:
            logger.warning(f"Cleanup error: {e}")
            
    except Exception as e:
        logger.error(f"Subprocess error: {e}")
        analysis['status'] = 'error'
        analysis['error'] = str(e)

@app.route('/api/video/processed/<video_id>', methods=['GET'])
def get_processed_video(video_id):
    """Serve the processed video with skeleton overlay"""
    from flask import send_file
    
    analysis = video_analyses.get(video_id)
    
    if not analysis:
        return jsonify({'error': 'Video ID not found'}), 404
    
    processed_video = analysis.get('processed_video')
    if not processed_video or not os.path.exists(processed_video):
        return jsonify({'error': 'Processed video not ready'}), 404
    
    # Determine MIME type based on extension
    if processed_video.endswith('.avi'):
        mimetype = 'video/x-msvideo'
    elif processed_video.endswith('.webm'):
        mimetype = 'video/webm'
    else:
        mimetype = 'video/mp4'
    
    return send_file(processed_video, mimetype=mimetype, as_attachment=False)

@app.route('/api/video/status/<video_id>', methods=['GET'])
def get_video_status(video_id):
    """Get video analysis status"""
    analysis = video_analyses.get(video_id)
    
    if not analysis:
        return jsonify({'status': 'not_found', 'error': 'Video ID not found'})
    
    # Check if processed video is ready
    has_processed_video = False
    if analysis.get('processed_video') and os.path.exists(analysis.get('processed_video', '')):
        has_processed_video = True
    
    return jsonify({
        'status': analysis['status'],
        'progress': analysis['progress'],
        'reps': analysis['reps'],
        'form_score': analysis['form_score'],
        'avg_form_score': analysis['avg_form_score'],
        'grade': analysis['grade'],
        'state': analysis['state'],
        'feedback': analysis['feedback'],
        'error': analysis.get('error'),
        'has_processed_video': has_processed_video,
        'processed_video_url': f'/api/video/processed/{video_id}' if has_processed_video else None
    })

@app.route('/api/video/analyze_frame', methods=['POST'])
def analyze_video_frame():
    """Analyze a single frame from video (real-time overlay)"""
    if 'frame' not in request.files:
        return jsonify({'success': False, 'error': 'No frame provided'})
    
    video_id = request.form.get('video_id')
    analysis = video_analyses.get(video_id)
    
    if not analysis:
        return jsonify({'success': False, 'error': 'Video ID not found'})
    
    # DISABLED: This endpoint creates new PoseEstimator which causes memory issues
    # Video analysis is handled by subprocess instead
    return jsonify({
        'success': False, 
        'error': 'Real-time frame analysis disabled. Use subprocess-based video analysis instead.',
        'reps': analysis.get('reps', 0) if analysis else 0,
        'form_score': analysis.get('form_score', 100) if analysis else 100,
        'grade': analysis.get('grade', 'A') if analysis else 'A',
        'state': analysis.get('state', 'PROCESSING') if analysis else 'PROCESSING',
        'feedback': analysis.get('feedback', '') if analysis else ''
    })

if __name__ == '__main__':
    try:
        # List available exercises on startup
        exercises = get_available_exercises()
        logger.info(f"Available exercises: {exercises}")
        
        logger.info("Starting the Flask application on http://127.0.0.1:5000")
        print("=" * 50)
        print("🏋️ FITNESS TRAINER WITH POSE ESTIMATION")
        print("=" * 50)
        print(f"📋 Available exercises: {len(exercises)}")
        for ex in exercises:
            print(f"   • {ex}")
        print("-" * 50)
        print("🌐 Open http://127.0.0.1:5000 in your browser")
        print("=" * 50)
        app.run(debug=False, threaded=True, use_reloader=False)
    except Exception as e:
        logger.error(f"Failed to start application: {e}")
        traceback.print_exc()
